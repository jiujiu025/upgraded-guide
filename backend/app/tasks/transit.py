"""待开通中转的自动重试。

付款后中转没配成，订单会停在 ``pending_transit``：住宅 IP 已经买了（钱已花），
只是 3x-ui 上的入站/出站/路由没配完。这个任务负责把这些单自动补完，
不再需要人盯着「中转面板 → 待配中转」去点。

三条设计约束（都是钱和客户体验）：

1. **绝不重复买 IP**。只处理 ``pending_transit`` 且已有 ``transit_provisions``
   记录的单，走 ``deliver_pending_transit`` / ``apply_upgrade_transit`` ——
   入站已建就复用，只补缺的步骤，全程不碰上游下单接口。
2. **重启是有代价的**。每次补中转都要改 Xray 模板并重启，同机客户瞬断 1-3 秒。
   所以：每轮只跑 ``batch_limit`` 单（默认 3），同一个任务名走分布式锁，
   并保证一轮里同一台面板最多被重启一次（同机后续订单留到下一轮）。
3. **越失败越慢**。用 ``attempt_count`` 做指数退避（15 → 30 → 60 分钟封顶），
   跑到 ``max_attempts`` 就停止自动重试、只报出来交人工。否则一张"面板凭据坏了"
   的单会每 15 分钟把整台机器的客户踢一次。

人工重试（``POST /admin/orders/{id}/retry-transit`` 与前端「重试」按钮）完全保留，
且**不受这里的退避与上限约束**——人是在明确说"现在就要"。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Order, TransitProvision
from app.models.base import utcnow
from app.services.log_service import write_log

# 退避阶梯（分钟）。第 1 次失败后等 15 分钟，第 2 次 30，第 3 次及以后 60（封顶）。
BACKOFF_STEPS = (15, 30, 60)


def backoff_minutes(attempts: int) -> int:
    """失败 n 次之后，要等多久才允许下一次自动重试。"""
    if attempts <= 1:
        return BACKOFF_STEPS[0]
    if attempts == 2:
        return BACKOFF_STEPS[1]
    return BACKOFF_STEPS[-1]


def _due(provision: TransitProvision, now: datetime) -> bool:
    if provision.last_attempt_at is None:
        return True
    return provision.last_attempt_at + timedelta(minutes=backoff_minutes(provision.attempt_count)) <= now


def _pending_orders(db: Session, limit: int) -> list[Order]:
    """按"最久没动过的先跑"排序，避免某几张单反复占坑把后面的饿死。"""
    return list(db.scalars(
        select(Order)
        .where(Order.status == "pending_transit")
        .order_by(Order.confirmed_at.is_(None), Order.confirmed_at, Order.id)
        .limit(max(limit * 4, 20))
    ).all())


def retry_pending_transit(db: Session, *, now: datetime, limit: int = 3,
                          max_attempts: int = 8) -> dict:
    """补做积压的中转。返回统计，供定时任务流水与日志查看。"""
    from app.services.procurement_service import apply_upgrade_transit, deliver_pending_transit
    from app.services.transit_service import TransitNotConfigured, TransitProvisionError, restore_purchase_transit

    settings = get_settings()
    stats = {"scanned": 0, "attempted": 0, "succeeded": 0, "failed": 0,
             "deferred_same_vps": 0, "gave_up": 0}
    if not settings.transit_retry_enabled:
        return {**stats, "disabled": True}

    candidates = _pending_orders(db, limit)
    stats["scanned"] = len(candidates)
    if not candidates:
        return stats

    # 本轮已经重启过的面板：同机只重启一次，后面的单留到下一轮（重启是有代价的）
    touched_vps: set[int] = set()
    attempted = 0

    for order in candidates:
        if attempted >= limit:
            break

        records = list(db.scalars(
            select(TransitProvision).where(TransitProvision.order_id == order.id)
            .order_by(TransitProvision.line_index)
        ).all())
        if not records and order.order_type == "purchase":
            db.refresh(order, with_for_update=True)
            if restore_purchase_transit(db, order):
                records = list(db.scalars(select(TransitProvision).where(TransitProvision.order_id == order.id)))
        if not records and order.order_type == "upgrade":
            # 缺少原出口时第一次配机前就会返回，仍要有记录供后台追踪和退避。
            record = TransitProvision(order_id=order.id, line_index=1, line_id=order.renewal_line_id)
            db.add(record)
            db.flush()
            records = [record]
        if not records:
            # 没有中转记录 = 采购没落地，不是这个任务的活（交给人工核对上游单号）
            write_log(db, "warning", "transit", "transit_retry_skipped",
                      f"订单 {order.order_no} 停在待开通中转但没有中转记录，跳过自动重试",
                      detail="可能是采购记录异常，请人工核对上游单号", order_id=order.id)
            db.commit()
            continue

        exhausted = [item for item in records if (item.attempt_count or 0) >= max_attempts]
        if exhausted and len(exhausted) == len(records):
            stats["gave_up"] += 1
            # 只报一次：靠 error_code 打标，避免每轮都刷同样一条
            if not any(item.error_code == "TRANSIT_RETRY_EXHAUSTED" for item in records):
                for item in records:
                    item.error_code = "TRANSIT_RETRY_EXHAUSTED"
                write_log(db, "error", "transit", "transit_retry_exhausted",
                          f"订单 {order.order_no} 已自动重试 {max_attempts} 次仍未成功，停止自动重试",
                          detail=f"最后错误步骤：{records[0].last_error_step or '未知'}；"
                                 f"原因：{records[0].error_message or '无'}\n"
                                 f"请人工处理：面板凭据/端口段/国家映射，或在面板上手工建入站",
                          order_id=order.id, vps_id=records[0].transit_vps_id)
                db.commit()
            continue

        due_records = [item for item in records if _due(item, now)]
        if not due_records:
            continue  # 还在退避窗口内
        vps_ids = {item.transit_vps_id for item in due_records if item.transit_vps_id}
        if vps_ids & touched_vps:
            stats["deferred_same_vps"] += 1
            continue

        attempted += 1
        stats["attempted"] += 1
        kind = "升级单" if order.order_type == "upgrade" else "采购单"
        write_log(db, "info", "transit", "transit_retry_start",
                  f"自动重试订单 {order.order_no} 的中转（{kind}，第 "
                  f"{(records[0].attempt_count or 0) + 1} 次）",
                  detail=f"上次错误步骤={records[0].last_error_step or '无'}；"
                         f"机器={records[0].transit_vps_id or '未分配'}",
                  order_id=order.id, vps_id=records[0].transit_vps_id)
        db.commit()
        touched_vps |= vps_ids

        previous_attempts = {row.id: row.attempt_count or 0 for row in due_records}
        try:
            if order.order_type == "upgrade":
                outcome = apply_upgrade_transit(db, order.id)
                ok = outcome == "active"
                detail = f"升级结果={outcome}"
            else:
                created = deliver_pending_transit(db, order, actor=None)
                ok = bool(created)
                detail = f"生成线路={','.join(str(item) for item in created) or '无'}"
        except (TransitNotConfigured, TransitProvisionError) as exc:
            db.rollback()
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
        except Exception as exc:  # noqa: BLE001 - 单笔异常不能拖垮整轮
            db.rollback()
            ok = False
            detail = f"{type(exc).__name__}: {exc}"

        if ok:
            stats["succeeded"] += 1
            write_log(db, "info", "transit", "transit_retry_succeeded",
                      f"订单 {order.order_no} 自动重试中转成功",
                      detail=detail[:800], order_id=order.id)
        else:
            stats["failed"] += 1
            for item in due_records:
                if (item.attempt_count or 0) <= previous_attempts[item.id]:
                    item.attempt_count = previous_attempts[item.id] + 1
                    item.last_attempt_at = now
            write_log(db, "error", "transit", "transit_retry_failed",
                      f"订单 {order.order_no} 自动重试中转仍失败",
                      detail=f"{detail}\n下次自动重试将在 "
                             f"{backoff_minutes((records[0].attempt_count or 0) + 1)} 分钟后",
                      order_id=order.id)
        db.commit()

    return stats


def pending_transit_lines(db: Session, *, limit: int = 20) -> list[dict]:
    """「待配中转」页面的数据源：订单 + 卡在哪一步 + 试了几次 + 下次什么时候再试。"""
    rows = db.execute(
        select(Order, TransitProvision)
        .join(TransitProvision, TransitProvision.order_id == Order.id)
        .where(Order.status == "pending_transit")
        .order_by(Order.confirmed_at, Order.id)
        .limit(limit)
    ).all()
    now = utcnow()
    result = []
    for order, record in rows:
        wait = None
        if record.last_attempt_at is not None:
            next_at = record.last_attempt_at + timedelta(minutes=backoff_minutes(record.attempt_count or 0))
            wait = max(0, int((next_at - now).total_seconds() // 60))
        result.append({
            "order_id": order.id,
            "order_no": order.order_no,
            "order_type": order.order_type,
            "line_index": record.line_index,
            "status": record.status,
            "step": record.last_error_step,
            "attempt_count": record.attempt_count or 0,
            "next_retry_in_minutes": wait,
            "vps_id": record.transit_vps_id,
            "inbound_port": record.inbound_port,
            "exit_ip": record.exit_ip,
            "error_code": record.error_code,
            "error_message": record.error_message,
        })
    return result


def transit_retry_summary(db: Session) -> dict:
    """给中转面板页顶部一句话：有多少单在等、其中多少已经放弃自动重试。"""
    total = db.scalar(
        select(TransitProvision.id).select_from(TransitProvision)
        .join(Order, Order.id == TransitProvision.order_id)
        .where(Order.status == "pending_transit").limit(1)
    )
    exhausted = db.scalar(
        select(TransitProvision.id).select_from(TransitProvision)
        .join(Order, Order.id == TransitProvision.order_id)
        .where(Order.status == "pending_transit",
               TransitProvision.error_code == "TRANSIT_RETRY_EXHAUSTED").limit(1)
    )
    settings = get_settings()
    return {
        "enabled": settings.transit_retry_enabled,
        "interval_minutes": settings.transit_retry_interval_minutes,
        "batch_limit": settings.transit_retry_batch_limit,
        "max_attempts": settings.transit_retry_max_attempts,
        "has_pending": total is not None,
        "has_exhausted": exhausted is not None,
    }
