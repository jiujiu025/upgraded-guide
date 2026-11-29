"""任务注册表：调度进程按这里的间隔轮询执行。"""

from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.tasks import lines, notifications, orders, payments, suppliers, transit, wallet


@dataclass(frozen=True)
class TaskSpec:
    name: str
    title: str
    interval_minutes: int
    handler: Callable[..., dict]


def _close_expired_orders(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return orders.close_expired_orders(db, now=now, timeout_minutes=settings.order_payment_timeout_minutes)


def _line_expiry_reminders(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return lines.line_expiry_reminders(db, now=now, reminder_days=settings.line_reminder_day_list)


def _expire_lines(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return lines.expire_lines(db, now=now, grace_hours=settings.line_expiry_grace_hours)


def _payment_reconcile(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return payments.reconcile_payments(db, now=now, grace_minutes=settings.payment_reconcile_grace_minutes)


def _wallet_audit(db: Session, now: datetime) -> dict:
    return wallet.audit_wallet(db, now=now)


def _supplier_catalog_refresh(db: Session, now: datetime) -> dict:
    return suppliers.refresh_catalog(db, now=now)


def _supplier_quotes_refresh(db: Session, now: datetime) -> dict:
    return suppliers.refresh_quotes(db, now=now)


def _supplier_inventory_refresh(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return suppliers.refresh_inventory(
        db,
        now=now,
        batch_size=settings.supplier_inventory_batch_size,
        stale_minutes=settings.supplier_inventory_ttl_minutes,
    )


def _notification_dispatch(db: Session, now: datetime) -> dict:
    return notifications.notification_dispatch(db, now)


def _telegram_bind_helper(db: Session, now: datetime) -> dict:
    return notifications.telegram_bind_helper(db, now)


def _transit_retry(db: Session, now: datetime) -> dict:
    settings = get_settings()
    return transit.retry_pending_transit(
        db, now=now,
        limit=settings.transit_retry_batch_limit,
        max_attempts=settings.transit_retry_max_attempts,
    )


def _purge_system_logs(db: Session, now: datetime) -> dict:
    """系统日志只留 30 天：它是排障用的，不是账本，没必要无限增长。"""
    from app.services.log_service import purge_old

    return {"deleted": purge_old(db, days=30)}


# 顺序即执行顺序：先跑影响钱和客户的，再跑上游刷新；库存是唯一需要逐个国家
# 串行请求的任务，放最后，避免它拖慢同一轮里的关单和到期提醒。
# 钱包巡检是只读的且很快，紧跟支付对账，保证"钱有问题"在每轮最早被看见。
SPECS = (
    TaskSpec("payment_reconcile", "支付对账与挂单清理", 15, _payment_reconcile),
    # 每天一次：账的变化以天为单位，跑太勤除了多写流水没有收益。
    TaskSpec("wallet_audit", "钱包账本巡检", 1440, _wallet_audit),
    # 日志清理：每天一次，删 30 天前的运行日志；审计日志不在这里动。
    # 必须排在库存刷新之前——库存是唯一串行请求几十个国家的任务，要留在最后。
    TaskSpec("purge_system_logs", "清理过期系统日志", 1440, _purge_system_logs),
    TaskSpec("close_expired_orders", "关闭超时未支付订单", 30, _close_expired_orders),
    # 到期标记必须排在提醒之前：同一轮里先把已到期的线路落成 expired，再算即将到期，
    # 避免刚过期的线路被"提醒"了一遍却没从正常列表里消失。
    TaskSpec("expire_lines", "线路到期标记", 60, _expire_lines),
    TaskSpec("line_expiry_reminders", "线路到期提醒", 360, _line_expiry_reminders),
    # 通知分发：站内信落库后 1 分钟内推到企微等渠道；幂等靠投递流水唯一约束。
    TaskSpec("notification_dispatch", "通知渠道分发", 1, _notification_dispatch),
    # Telegram 绑定助手：替 bot 收 /start 与 /id，回 chat_id 并缓存最近会话。
    # 只有用户主动发消息才有活干，1 分钟一轮的成本就是一次短请求。
    TaskSpec("telegram_bind_helper", "Telegram 绑定助手", 1, _telegram_bind_helper),
    # 待开通中转自动重试。排在这里是因为它要改面板模板并重启 Xray：
    # 每轮最多 3 单、同机每轮只重启一次，别和上面的关单/到期挤在一起。
    TaskSpec("transit_retry", "待开通中转自动重试",
              get_settings().transit_retry_interval_minutes, _transit_retry),
    TaskSpec("supplier_catalog_refresh", "供应商目录刷新", 360, _supplier_catalog_refresh),
    TaskSpec("supplier_quotes_refresh", "供应商报价刷新", 360, _supplier_quotes_refresh),
    TaskSpec("supplier_inventory_refresh", "供应商库存刷新（按国家轮转）", 30, _supplier_inventory_refresh),
)

TASKS: dict[str, TaskSpec] = {spec.name: spec for spec in SPECS}
