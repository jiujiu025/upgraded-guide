"""付款后自动向上游采购静态住宅，并把拿到的代理账号直接交付给客户。

为什么要单独一个服务，而不是塞进交付接口：

- 上游下单是**扣钱**的动作，必须有幂等键（procurements 的 order_id + line_index），
  重复触发只能真实下单一次；
- 上游没有幂等键，失败**不能自动重试**，只能转人工——否则一次超时就是两次扣款；
- 采购成功后要走和手工交付一样的线路生成逻辑，否则客户看到的东西会分成两套。

交付给客户的是代理账号（IP + 端口 + 账号 + 密码），拼成 socks5:// 链接，
因此二维码与 Clash 订阅可以直接复用。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    CatalogCityOption,
    Customer,
    CustomerLine,
    IpAsset,
    Node,
    Order,
    Procurement,
    Product,
    Region,
    Supplier,
)
from app.services.audit_service import write_audit
from app.services.log_service import write_log
from app.services.order_service import claim_delivery_slot, notify_order_parties
from app.services.settings_service import auto_procurement_enabled
from app.services.subscription_service import issue_token
from app.services.supplier_service import ensure_supplier
from app.services.transit_service import (
    TransitNotConfigured,
    TransitProvisionError,
    provision_transit,
    requires_transit,
)
from app.suppliers.base import SupplierError
from app.suppliers.factory import build_readonly_adapter
from app.suppliers.global_proxy import DAYS_TIMELEN

# 采购永远是买同一个东西：上游的静态住宅 IP。
# 三类产品线共用这一个货源，社媒/直播只是多一层中转（见 transit_service）。
PROCURABLE_CATEGORIES = {
    "static_residential", "social_media", "live_stream_mobile", "live_stream_pc",
}

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _supplier_of(db: Session) -> Supplier | None:
    return ensure_supplier(db, "quanqiudaili")


def _city_name(db: Session, order: Order) -> str | None:
    """客户选了城市码时要换成上游认的城市名（上游按名字下单，不认我们的码）。

    同一个国家 + 城市码可能在多行里出现（分类各一行，社媒/直播复用住宅清单时
    城市码相同）：按订单产品的分类先精确匹配，没命中再按国家 + 城市码兜底，
    避免 ``scalar`` 在多行时取到不确定的那一行。
    """
    code = (order.requested_city_code or "").strip()
    if not code:
        return None
    region = db.get(Region, order.region_id) if order.region_id else None
    if region is None:
        return None
    product = db.get(Product, order.product_id) if order.product_id else None
    category = product.resource_category if product is not None else None
    if category:
        row = db.scalar(select(CatalogCityOption).where(
            CatalogCityOption.country_code == region.country_code,
            CatalogCityOption.city_code == code,
            CatalogCityOption.resource_category == category,
        ))
        if row is not None:
            return row.city_name
    # 没有该分类自己的行（社媒/直播复用住宅清单）：按国家 + 城市码兜底。
    # 城市名在同一国家内唯一；显式排序让结果确定。
    row = db.scalar(select(CatalogCityOption).where(
        CatalogCityOption.country_code == region.country_code,
        CatalogCityOption.city_code == code,
    ).order_by(CatalogCityOption.id))
    return row.city_name if row else code


def _build_node_link(account, region_name: str, index: int, quantity: int) -> str:
    """把上游代理账号拼成 socks5 分享链接，客户端与订阅都按这一条走。"""
    host = account.ip or account.host or ""
    label = f"{region_name}-静态IP" + (f"-{index}" if quantity > 1 else "")
    from urllib.parse import quote

    credential = quote(f"{account.username}:{account.password}", safe=":@")
    return f"socks5://{credential}@{host}:{account.port or 0}#{quote(label)}"


def _ensure_placeholder_node(db: Session, *, server: str, port: int, protocol: str,
                             region_id: int, name: str) -> Node:
    """客户线路必须有 node_id。按 (server, port, 协议) 复用，避免一单一行。"""
    node = db.scalar(select(Node).where(
        Node.server == server,
        Node.port == port,
        Node.protocol == protocol,
        Node.region_id == region_id,
    ))
    if node is None:
        node = Node(name=name[:120], server=server, port=port,
                    protocol=protocol, region_id=region_id, is_enabled=True)
        db.add(node)
        db.flush()
    return node


def _link_provision(db: Session, order_id: int, line_index: int, line_id: int) -> None:
    """把中转记录关联到最终线路：后台重试时要能反查这条入站对应哪个客户。"""
    from app.models import TransitProvision

    record = db.scalar(select(TransitProvision).where(
        TransitProvision.order_id == order_id, TransitProvision.line_index == line_index,
    ))
    if record is not None:
        record.line_id = line_id


def _fail(db: Session, record: Procurement, code: str, message: str, customer: Customer | None,
          order: Order) -> Procurement:
    record.status = "failed"
    record.error_code = code
    record.error_message = message[:500]
    # 系统动作也要留痕：失败原因必须能在审计里查到，不能只躺在 procurements 表里
    write_audit(db, None, "procure_fail", "order", order.id, f"采购失败：{code} {message[:200]}")
    write_log(db, "error", "procurement", "procurement_failed",
              f"订单 {order.order_no} 采购失败：{code}",
              detail=message[:800], order_id=order.id)
    db.commit()
    if customer is not None:
        notify_order_parties(
            db, customer, order, "自动采购失败",
            f"订单 {order.order_no} 自动采购未成功（{message[:80]}），已转人工处理，无需重复付款。",
            "procurement",
        )
        db.commit()
    return record


def _await_transit(db: Session, *, order: Order, record: Procurement, customer: Customer | None,
                   upstream_no: str, exc: Exception, now: datetime, code: str | None = None) -> Procurement:
    """中转没配好：订单停在待配中转，绝不标记 failed。

    IP 已经买了（钱已扣），标 failed 会诱导人工重试，重试就是再买一次。
    这里同时把上游单号写进审计，出问题时能凭单号去上游对账。
    """
    order.status = "pending_transit"
    order.confirmed_at = order.confirmed_at or now
    record.status = "awaiting_transit"
    record.error_code = code or getattr(exc, "code", "TRANSIT_NOT_READY")
    record.error_message = f"{type(exc).__name__}: {exc}"[:500]
    write_audit(db, None, "procure_awaiting_transit", "order", order.id,
                f"上游单号={upstream_no}; 原因={str(exc)[:200]}")
    write_log(db, "error", "transit", "transit_provision_failed",
              f"订单 {order.order_no} 中转未完成：{record.error_code}",
              detail=f"上游单号={upstream_no}\n出口已买，不会重复扣款；"
                     f"下一步：后台「中转面板 → 待配中转」重试（定时任务也会自动重试）\n"
                     f"{type(exc).__name__}: {exc}"[:1500], order_id=order.id)
    db.commit()
    if customer is not None:
        notify_order_parties(
            db, customer, order, "线路正在配置中转",
            f"订单 {order.order_no} 的住宅 IP 已就绪，正在配置专线中转，配置完成后即可使用。",
            "procurement",
        )
        db.commit()
    return record


def _create_customer_lines(
    db: Session,
    *,
    order: Order,
    customer: Customer | None,
    accounts: list,
    endpoints: list,
    region: Region,
    now: datetime,
    upstream_order_no: str,
) -> list[int]:
    """把采购到的账号变成客户线路。

    三类产品共用这里：静态住宅交付 socks5 直连，社媒/直播交付中转入口（vless），
    差别只在 ``endpoints`` 有没有值——这样两条路径不会长出两套交付逻辑。
    """
    settings = get_settings()
    public_base = (settings.frontend_origin or "").rstrip("/")
    token = issue_token(customer.id) if customer else None
    subscription = f"{public_base}/api/sub/{token}" if public_base and token else None
    created: list[int] = []
    for index, account in enumerate(accounts, start=1):
        if not claim_delivery_slot(db, order.id, now):
            # 占位失败说明数量已满或订单不在可交付状态——这是"多发了一条"的最后一道闸，
            # 必须留痕，否则客户会收到比订单更少的线路而没人知道为什么。
            write_log(db, "warning", "procurement", "delivery_slot_rejected",
                      f"订单 {order.order_no} 第 {index} 条交付占位失败，已停止继续生成线路",
                      detail=f"已交付={order.delivered_quantity} 订购={order.quantity} 状态={order.status}",
                      order_id=order.id)
            break
        db.expire(order)
        db.refresh(order)
        expires_at = account.expires_at or (now + timedelta(days=order.billing_days))
        endpoint = endpoints[index - 1] if index <= len(endpoints) else None
        if endpoint is not None:
            # 社媒/直播交付的是**中转入口**，不是住宅 IP 本身：
            # 客户连 vless，出口才是刚买的住宅 IP，所以 static_ip 写出口而不是入口。
            link = endpoint.link or _build_node_link(account, region.name, index, len(accounts))
            node = _ensure_placeholder_node(
                db, server=endpoint.server, port=endpoint.port, protocol=endpoint.protocol,
                region_id=region.id, name=endpoint.remark or f"{region.name} 专线 {index}",
            )
            static_ip = endpoint.exit_ip or account.ip
        else:
            link = _build_node_link(account, region.name, index, len(accounts))
            node = _ensure_placeholder_node(
                db, server=account.ip or account.host or "", port=account.port or 0,
                protocol="socks5", region_id=region.id,
                name=f"{region.name} 静态IP {account.ip or ''}".strip(),
            )
            static_ip = account.ip
        line = CustomerLine(
            customer_id=order.customer_id, node_id=node.id, product_id=order.product_id,
            order_id=order.id, static_ip=static_ip, started_at=now, expires_at=expires_at,
            node_link=link,
            subscription_url=subscription,
            node_qr_data=link,
            subscription_qr_data=subscription,
            customer_note=f"上游单号 {upstream_order_no}",
        )
        db.add(line)
        db.flush()
        created.append(line.id)
        if endpoint is not None:
            _link_provision(db, order.id, index, line.id)
        if order.delivered_line_id is None:
            order.delivered_line_id = line.id
        # 台账回填"谁在用"：同一个 IP 在资源池里从此显示为使用中 + 客户名。
        # 找不到台账（例如入池那一步失败了）不影响交付，只留一条日志。
        asset = db.scalar(select(IpAsset).where(
            IpAsset.ip == static_ip, IpAsset.port == int(getattr(account, "port", 0) or 0),
        ))
        if asset is not None:
            asset.status = "in_use"
            asset.customer_id = order.customer_id
            asset.order_id = order.id
            asset.line_id = line.id
            db.flush()
        else:
            write_log(db, "warning", "ip_pool", "asset_not_found",
                      f"订单 {order.order_no} 第 {index} 条线路的出口 {static_ip} 不在资源池台账里",
                      detail="线路已正常生成；如需在资源池看到它，请手动补录这条 IP",
                      order_id=order.id, line_id=line.id)
        write_log(db, "info", "transit" if endpoint is not None else "procurement",
                  "line_created",
                  f"订单 {order.order_no} 第 {index} 条线路已生成 #{line.id}"
                  f"（{'中转入口' if endpoint is not None else '直连'} {node.server}:{node.port}）",
                  detail=f"出口={static_ip} 到期={expires_at:%Y-%m-%d} 节点={node.id}",
                  order_id=order.id, line_id=line.id)
    return created


def _register_assets(db: Session, *, order: Order, record: Procurement, result, region: Region,
                     city_name: str | None, product: Product) -> list:
    """把刚买到的 IP 写进资源池台账，返回成功的台账对象（按上游返回顺序）。

    台账是"看得见"的需求，交付是"能用"的需求，两者的失败不能互相拖累：
    这里任何异常都只记日志、返回已入库的部分，调用方照常用上游账号交付。
    """
    from app.services.ip_pool_service import register_supplier_ip

    ip_type = (product.resource_category or "").strip() or None
    assets = []
    for account in result.accounts:
        try:
            asset = register_supplier_ip(
                db, ip=account.ip, port=account.port,
                username=getattr(account, "username", None),
                password=getattr(account, "password", None),
                region_id=region.id, country_code=region.country_code,
                city_name=city_name, supplier_id=record.supplier_id,
                source_ref=result.order_number, procurement_id=record.id,
                ip_type=ip_type, expires_at=getattr(account, "expires_at", None),
                order=order,
            )
            if asset is not None:
                assets.append(asset)
        except Exception as exc:  # noqa: BLE001 - 台账失败不能影响已扣款的交付
            logger.exception("IP 入池失败 order=%s ip=%s", order.id, account.ip)
            write_log(db, "warning", "ip_pool", "asset_register_failed",
                      f"订单 {order.order_no} 的 IP {account.ip} 未能写入资源池",
                      detail=f"{type(exc).__name__}: {exc}"[:800], order_id=order.id)
    db.commit()
    if assets:
        write_log(db, "info", "ip_pool", "assets_registered",
                  f"订单 {order.order_no} 的 {len(assets)} 个 IP 已进入资源池",
                  detail=f"上游单号={result.order_number} 地区={region.name} "
                         f"城市={city_name or '-'} 分类={ip_type or '-'}",
                  order_id=order.id)
        db.commit()
    return assets


def auto_procure_order(db: Session, order: Order, *, trigger: str = "payment") -> Procurement | None:
    """付款成功后尝试自动采购。不满足条件时静默返回 None，不影响原有流程。"""
    # 后台开关优先（可随时掐断），没有记录才看环境变量
    if not auto_procurement_enabled(db):
        return None
    if order.order_type != "purchase" or order.source_type == "resource_pool":
        return None
    product = db.get(Product, order.product_id)
    if product is None or (product.resource_category or "") not in PROCURABLE_CATEGORIES:
        return None
    region = db.get(Region, order.region_id or product.region_id)
    if region is None or not region.country_code:
        return None
    # 已经买成功过就直接返回，避免重复下单（放在状态检查之前：交付完的订单也要能查到记录）
    done = db.scalar(select(Procurement).where(
        Procurement.order_id == order.id, Procurement.status == "succeeded",
    ))
    if done is not None:
        return done
    # 余额支付成功直接把订单置成 paid；交付占位只认 pending_delivery，这里推进一步。
    if order.status == "paid":
        order.status = "pending_delivery"
        order.confirmed_at = order.confirmed_at or _utcnow()
        db.commit()
    elif order.status not in {"pending_delivery", "partially_delivered"}:
        return None

    customer = db.scalar(select(Customer).where(Customer.id == order.customer_id, Customer.is_deleted.is_(False)))
    supplier = _supplier_of(db)
    if supplier is None:
        return None

    timelen = DAYS_TIMELEN.get(order.billing_days)
    request = {
        "order_no": order.order_no,
        "quantity": order.quantity,
        "billing_days": order.billing_days,
        "country": region.country_code,
        "city": _city_name(db, order),
        "segment": order.requested_ip_segment or None,
        "trigger": trigger,
    }
    if timelen is None:
        record = Procurement(order_id=order.id, line_index=0, supplier_id=supplier.id,
                             supplier_code=supplier.code, status="manual",
                             request_payload=json.dumps(request, ensure_ascii=False),
                             error_code="UNSUPPORTED_PERIOD",
                             error_message=f"上游没有 {order.billing_days} 天档位")
        db.add(record)
        db.commit()
        return record

    # 失败过的单子要能重试：唯一键是 (order_id, line_index)，不能新建第二行，
    # 复用同一行并把状态改回 pending。succeeded / pending 直接返回，不再下单。
    existing = db.scalar(select(Procurement).where(
        Procurement.order_id == order.id, Procurement.line_index == 0,
    ))
    if existing is not None:
        if existing.status in {"succeeded", "pending"}:
            return existing
        existing.status = "pending"
        existing.error_code = None
        existing.error_message = None
        existing.request_payload = json.dumps(request, ensure_ascii=False)
        db.commit()
        record = existing
    else:
        record = Procurement(
            order_id=order.id, line_index=0, supplier_id=supplier.id, supplier_code=supplier.code,
            status="pending", request_payload=json.dumps(request, ensure_ascii=False),
        )
        try:
            db.add(record)
            db.commit()
        except IntegrityError:
            # 并发触发：另一个请求已经在买，直接读它的结果
            db.rollback()
            return db.scalar(select(Procurement).where(
                Procurement.order_id == order.id, Procurement.line_index == 0,
            ))

    adapter = build_readonly_adapter(db, supplier)
    segments = None
    if order.requested_ip_segment and "." in order.requested_ip_segment:
        segments = [(order.requested_ip_segment.strip(), order.quantity)]
    try:
        result = adapter.buy_static_ip(
            quantity=order.quantity,
            timelen=timelen,
            country_code=region.country_code,
            city=request["city"],
            segments=segments,
            remark=order.order_no,
        )
    except SupplierError as exc:
        # 超时/限流都不重试：上游没有幂等键，重试等于重复扣款。
        # 上游原始响应落到 response_payload，运维才能判断是余额不足还是参数问题。
        payload = getattr(exc, "payload", None)
        if payload:
            record.response_payload = json.dumps(payload, ensure_ascii=False)[:2000]
        return _fail(db, record, getattr(exc, "code", "SUPPLIER_ERROR"), str(exc), customer, order)
    except Exception as exc:  # noqa: BLE001 - 采购是外部调用，任何异常都要落库转人工
        return _fail(db, record, "UNEXPECTED", f"{type(exc).__name__}: {exc}", customer, order)

    record.external_order_no = result.order_number
    record.response_payload = json.dumps(
        [{"ip": account.ip, "port": account.port, "username": account.username,
          "expires_at": account.expires_at.isoformat() if account.expires_at else None}
         for account in result.accounts], ensure_ascii=False,
    )
    # 上游已经扣钱了：先把单号与账号落盘，再去做中转。
    # 否则中转抛任何意外异常，事务回滚会把单号一起抹掉——钱花了、单号没了，
    # 只能去上游后台按 remark（订单号）捞。
    db.commit()

    # 采购到的 IP 先入「IP 资源池」台账：客户买静态住宅和运营专线都走这里，
    # 采购完就能在后台看到来源/地区/号段/谁在用。入库失败只记日志，不影响交付——
    # 台账是可见性需求，不能因为台账写不进去就把已经买了的 IP 卡住。
    _register_assets(db, order=order, record=record, result=result, region=region,
                     city_name=request["city"], product=product)

    now = _utcnow()
    # 社媒/直播比静态住宅多一跳 VPS 中转：IP 买到了不等于能交付。
    # 中转没配好就停在 pending_transit —— 绝不能把裸 IP 当专线交给客户。
    # 注意这里不能走 _fail：IP 已经买了（钱已扣），标 failed 会诱导人工重试，
    # 重试就是再买一次。
    transit_endpoints: list = []
    if requires_transit(product.resource_category):
        try:
            transit_endpoints = provision_transit(
                db, order=order, accounts=result.accounts,
                country_code=region.country_code, city_name=request["city"],
            )
        except (TransitNotConfigured, TransitProvisionError) as exc:
            return _await_transit(db, order=order, record=record, customer=customer,
                                  upstream_no=result.order_number, exc=exc, now=now)
        except Exception as exc:  # noqa: BLE001
            # 中转侧任何没预料到的异常（凭据解密失败、字段缺失……）也必须停在待配中转，
            # 不能让它冒到后台任务里：那会让采购记录永远停在 pending，客户什么都收不到。
            return _await_transit(db, order=order, record=record, customer=customer,
                                  upstream_no=result.order_number, exc=exc, now=now,
                                  code="TRANSIT_UNEXPECTED")

    created = _create_customer_lines(
        db, order=order, customer=customer, accounts=list(result.accounts),
        endpoints=transit_endpoints, region=region, now=now,
        upstream_order_no=result.order_number,
    )

    record.status = "succeeded"
    record.line_id = created[0] if created else None
    write_audit(db, None, "procure_success", "order", order.id,
                f"上游单号={result.order_number}; 线路={','.join(str(item) for item in created)}")
    write_log(db, "info", "procurement", "procurement_succeeded",
              f"订单 {order.order_no} 已采购并交付 {len(created)} 条线路",
              detail=f"上游单号={result.order_number}", order_id=order.id)
    db.commit()

    if customer is not None:
        notify_order_parties(
            db, customer, order, "线路已自动交付",
            f"订单 {order.order_no} 已自动开通 {len(created)} 条线路，可在「我的线路」查看 IP 与连接信息。",
            "delivery",
        )
        db.commit()
    return record


def run_auto_procure_in_background(order_id: int) -> None:
    """后台执行采购，不阻塞支付响应。

    上游下单最慢会卡到超时（默认 10 秒），放在支付请求里会让客户以为付款失败、
    重复点支付。这里用独立 session，异常只记日志——采购结果本身落在 procurements
    表里，后台能看到，不会因为日志丢了就查不到。
    """
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        order = db.get(Order, order_id)
        if order is None:
            return
        auto_procure_order(db, order, trigger="payment")
    except Exception:  # noqa: BLE001 - 后台任务不能把异常抛给调用方
        db.rollback()
        logger.exception("auto procure failed order_id=%s", order_id)
    finally:
        db.close()


def deliver_pending_transit(db: Session, order: Order, *, actor=None) -> list[int]:
    """待配中转的订单：补做中转并交付。给后台「重试配置中转」用。

    幂等：已 configured 的中转记录直接复用原链接；线路靠 ``claim_delivery_slot``
    原子占位，重复点击不会多建线路。
    """
    from types import SimpleNamespace

    from app.services.transit_service import retry_provision

    if order.status != "pending_transit":
        raise ValueError("订单不在待配中转状态")
    customer = db.scalar(select(Customer).where(
        Customer.id == order.customer_id, Customer.is_deleted.is_(False)))
    product = db.get(Product, order.product_id)
    region = db.get(Region, order.region_id or (product.region_id if product else 0))
    if customer is None or product is None or region is None:
        raise ValueError("客户、产品或地区不可用")

    write_log(db, "info", "transit", "retry_transit_start",
              f"订单 {order.order_no} 开始补配中转"
              f"{'（人工触发）' if actor else '（自动重试）'}",
              detail=f"客户={customer.name} 地区={region.name} 数量={order.quantity}",
              order_id=order.id, actor=actor)

    endpoints = retry_provision(db, order=order)
    # 出口账密已经在上次配置时加密留档，这里只要占位对象跑通交付循环
    placeholders = [SimpleNamespace(expires_at=None, ip="", host="", port=0) for _ in endpoints]

    # claim_delivery_slot 只认 pending_delivery / partially_delivered：
    # 中转已经配好，这一步是真正可以交付了，才推进状态。
    order.status = "pending_delivery"
    db.flush()

    record = db.scalar(select(Procurement).where(
        Procurement.order_id == order.id, Procurement.line_index == 0))
    upstream_no = record.external_order_no if record and record.external_order_no else order.order_no
    created = _create_customer_lines(
        db, order=order, customer=customer, accounts=placeholders, endpoints=endpoints,
        region=region, now=_utcnow(), upstream_order_no=upstream_no,
    )

    if record is not None:
        record.status = "succeeded"
        record.error_code = None
        record.error_message = None
        if created:
            record.line_id = created[0]
    write_audit(db, actor, "deliver", "order", order.id,
                f"中转配置完成；线路={','.join(str(item) for item in created)}")
    write_log(db, "info", "transit", "transit_delivered",
              f"订单 {order.order_no} 中转交付完成，生成 {len(created)} 条线路",
              detail=f"线路={','.join(str(item) for item in created) or '无'}；"
                     f"上游单号={upstream_no}",
              order_id=order.id)
    db.commit()

    notify_order_parties(
        db, customer, order, "线路已开通",
        f"订单 {order.order_no} 的专线中转已配置完成，共 {len(created)} 条线路，"
        "可在「我的线路」查看连接信息。",
        "delivery",
    )
    db.commit()
    return created


def run_upgrade_transit_in_background(order_id: int) -> None:
    """升级单收款后的后台中转任务。

    为什么放后台：改 Xray 模板要重启，最慢会卡十几秒，放在付款响应里会让客户
    以为没付成功、反复点支付。中转结果落在 transit_provisions 与系统日志里，
    失败了线路仍是 pending_transit，后台「待配中转」能重试。
    """
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        apply_upgrade_transit(db, order_id)
    except Exception:  # noqa: BLE001 - 后台任务不能把异常抛给调用方
        db.rollback()
        logger.exception("upgrade transit failed order_id=%s", order_id)
    finally:
        db.close()


def apply_upgrade_transit(db: Session, order_id: int) -> str:
    """给升级单把中转真正配上。成功把线路切回 active，失败停在待配中转。

    幂等：已经配好的直接返回；重试接口也走这里，所以不用担心重复建入站。
    """
    from app.services.transit_service import (
        TransitNotConfigured,
        TransitProvisionError,
        attach_upgrade_transit,
    )

    order = db.get(Order, order_id)
    if order is None or order.order_type != "upgrade" or not order.renewal_line_id:
        return "skipped"
    line = db.get(CustomerLine, order.renewal_line_id)
    if line is None or line.status == "deleted":
        return "skipped"

    product = db.get(Product, order.product_id)
    from app.services.transit_service import requires_transit
    if product is None or not requires_transit(product.resource_category):
        return "not_needed"

    try:
        endpoint = attach_upgrade_transit(db, order=order, line=line)
    except (TransitNotConfigured, TransitProvisionError) as exc:
        # 客户仍然能用原来的直连地址，所以这里不是故障单，只是"还没好"
        line.status = "pending_transit"
        write_log(db, "error", "transit", "upgrade_transit_failed",
                  f"升级单 {order.order_no} 中转未完成：{getattr(exc, 'code', 'NOT_READY')}",
                  detail=str(exc)[:800], order_id=order.id, line_id=line.id)
        db.commit()
        return "pending_transit"
    except Exception as exc:  # noqa: BLE001 - 面板侧的意外异常也要落在可恢复状态
        line.status = "pending_transit"
        write_log(db, "error", "transit", "upgrade_transit_failed",
                  f"升级单 {order.order_no} 中转异常：{type(exc).__name__}",
                  detail=str(exc)[:800], order_id=order.id, line_id=line.id)
        db.commit()
        return "pending_transit"

    line.status = "active" if line.expires_at and line.expires_at > _utcnow() else "expired"
    write_audit(db, None, "upgrade_transit_ready", "customer_line", line.id,
                f"升级单={order.order_no}; 入口={endpoint.server}:{endpoint.port}")
    write_log(db, "info", "transit", "upgrade_transit_ready",
              f"升级单 {order.order_no} 中转已配置：{endpoint.server}:{endpoint.port}",
              order_id=order.id, line_id=line.id)
    db.commit()
    if line.customer_id:
        customer = db.get(Customer, line.customer_id)
        if customer is not None:
            notify_order_parties(
                db, customer, order, "升级已完成，专线可用了",
                f"订单 {order.order_no} 的中转已配置完成，可在「我的线路」查看新的连接信息。"
                "到期时间不变。", "upgrade",
            )
            db.commit()
    return "active"
