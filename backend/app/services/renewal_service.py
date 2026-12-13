"""续费收款与上游履约分开，异常核查只查子账号，不重复扣款。"""
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import or_, select

from app.models import CustomerLine, IpAsset, Order, Procurement, Supplier, TransitProvision
from app.models.base import utcnow
from app.services.audit_service import write_audit
from app.services.order_service import ensure_payment_settled, settle_renewal
from app.services.settings_service import auto_procurement_enabled
from app.suppliers.factory import build_supplier_adapter
from app.suppliers.global_proxy import DAYS_TIMELEN
from app.tasks.notify import notify_admins


def original_resource(db, line):
    """仅承认有线路归属依据的出口。历史 IP 相同不足以证明是同一子账号。"""
    if line.order_id and db.scalar(select(Order.id).where(Order.id == line.order_id, Order.status == "refunded")):
        raise HTTPException(409, "原订单已退款，请重新购买")
    resources = db.scalars(select(IpAsset).where(or_(IpAsset.line_id == line.id, IpAsset.last_line_id == line.id))
                           .with_for_update().execution_options(populate_existing=True)).all()
    now = utcnow()
    ended = line.status == "expired" or line.expires_at <= now
    if not resources:
        managed = line.order_id and db.scalar(select(Procurement.id).where(Procurement.order_id == line.order_id))
        if managed or (line.static_ip and db.scalar(select(IpAsset.id).where(IpAsset.ip == line.static_ip))):
            return None, "replace" if ended else "unknown"
        # 人工线路没有上游采购记录，不能猜一个供应商去扣款。
        return None, "replace" if ended and line.static_ip else "manual"
    if len(resources) != 1:
        return None, "unknown"
    asset = resources[0]
    bound = asset.line_id == line.id and asset.customer_id == line.customer_id and asset.status == "in_use"
    free = (ended and asset.last_line_id == line.id and not asset.customer_id and not asset.line_id
            and asset.status == "idle" and asset.expires_at and asset.expires_at > now)
    if (not (bound or free) or (line.static_ip and asset.ip != line.static_ip)
            or (ended and (not asset.expires_at or asset.expires_at <= now))):
        return None, "replace" if ended else "unknown"
    if ended and db.scalar(select(TransitProvision.id).where(TransitProvision.line_id == line.id,
            TransitProvision.status.in_(("stopped", "stop_pending")))):
        return None, "unknown"
    if ended and asset.source == "supplier":
        # 本地仍有有效期不等于原子账号仍在。查询异常时不能把未知结果当成客户同意换号。
        supplier = db.get(Supplier, asset.supplier_id) if asset.supplier_id else None
        if not supplier or supplier.status != "active" or not asset.supplier_account_id:
            return None, "unknown"
        try:
            adapter = build_supplier_adapter(db, supplier)
            rows, total = adapter.list_sub_accounts(sub_account_ids=[asset.supplier_account_id])
        except Exception:
            return None, "unknown"
        if total == 0 and not rows:
            return None, "replace"
        if len(rows) != 1 or total != 1 or str(rows[0].external_id) != asset.supplier_account_id or not rows[0].expires_at:
            return None, "unknown"
        if rows[0].ip != asset.ip or rows[0].port != asset.port or rows[0].expires_at <= utcnow():
            return None, "replace"
    return asset, asset.source


def check_before_payment(db, order):
    if order.order_type != "renewal":
        return
    line = db.scalar(select(CustomerLine).where(CustomerLine.id == order.renewal_line_id,
                     CustomerLine.customer_id == order.customer_id).with_for_update().execution_options(populate_existing=True))
    if not line or line.status == "deleted":
        raise HTTPException(409, "原线路不可用，请核查")
    asset, mode = original_resource(db, line)
    if mode == "replace" and not order.replacement_confirmed_at:
        raise HTTPException(409, {"code": "replacement_required", "message": "原 IP 已不可用，请客户本人确认更换 IP 后再付款"})
    if mode == "unknown" or (order.renewal_asset_id and mode != "replace" and (not asset or asset.id != order.renewal_asset_id)):
        raise HTTPException(409, "原资源归属不明，请联系管理员核对")
    if mode == "replace":
        order.renewal_asset_id = None
    elif asset:
        order.renewal_asset_id = asset.id
    return line, asset, mode


def _exception(db, order, detail):
    order.status = "renewal_exception"
    marker = f"续费核查:{order.id}"
    notify_admins(db, "续费异常", f"订单 {order.order_no}：{detail}。请核查原子账号与到期时间，勿重复扣款。（{marker}）",
                  "renewal", marker=marker)
    write_audit(db, None, "renewal_exception", "order", order.id, detail)


def start_renewal(db, order, payment_status, *, callback=False, checked=None):
    if order.renewal_completed_at or order.status in {"renewal_pending", "renewal_exception"}:
        return
    try:
        line, asset, mode = checked or check_before_payment(db, order)
    except HTTPException:
        if not callback:
            raise
        order.payment_status = payment_status
        _exception(db, order, "付款后原资源发生变化")
        return
    order.payment_status = payment_status
    if mode == "replace":
        # 客户明确确认的换 IP 按新购交付，保留原线路编号作追溯；不改原占用者。
        order.order_type = "purchase"
        order.status = "pending_delivery" if payment_status == "credit_approved" else "paid"
        return
    if asset:
        asset.customer_id, asset.line_id, asset.order_id = line.customer_id, line.id, line.order_id
        asset.status = "in_use"
    if mode == "manual":
        settle_renewal(db, order, payment_status)
        if asset:
            asset.expires_at = line.expires_at
        return
    order.status = "renewal_pending"
    order.confirmed_at = utcnow()


def process_renewal(db, order_id, *, verify_only=False, actor=None):
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update().execution_options(populate_existing=True))
    if not order or order.order_type != "renewal" or order.renewal_completed_at:
        return
    if order.status not in ({"renewal_exception", "renewal_pending"} if verify_only else {"renewal_pending"}):
        return
    ensure_payment_settled(order)
    if not verify_only and order.renewal_attempted_at:
        return
    if not verify_only:
        # 在请求之前持久化尝试。进程中断时也只能核查，不能再次调用付费接口。
        order.renewal_attempted_at = utcnow()
        db.commit()
        db.refresh(order, with_for_update=True)
        if order.status != "renewal_pending":
            return
    line = db.scalar(select(CustomerLine).where(CustomerLine.id == order.renewal_line_id,
        CustomerLine.customer_id == order.customer_id).with_for_update().execution_options(populate_existing=True))
    asset = db.scalar(select(IpAsset).where(IpAsset.id == order.renewal_asset_id).with_for_update().execution_options(populate_existing=True))
    supplier = db.get(Supplier, asset.supplier_id) if asset and asset.supplier_id else None
    if (not line or line.status == "deleted" or not asset or asset.line_id != line.id or asset.status != "in_use"
            or (line.order_id and db.scalar(select(Order.id).where(Order.id == line.order_id, Order.status == "refunded")))
            or asset.customer_id != order.customer_id or asset.ip != line.static_ip or not asset.supplier_account_id
            or not supplier or supplier.status != "active" or order.billing_days not in DAYS_TIMELEN):
        _exception(db, order, "无法唯一定位原供应商子账号或续费周期")
    elif not verify_only and not auto_procurement_enabled(db):
        _exception(db, order, "自动采购开关关闭，未向上游发起续费")
    else:
        try:
            adapter = build_supplier_adapter(db, supplier)
            sub_id = asset.supplier_account_id
            if verify_only:
                accounts, total = adapter.list_sub_accounts(sub_account_ids=[sub_id])
                matches = [row.expires_at for row in accounts if str(row.external_id) == sub_id
                           and row.ip == asset.ip and row.port == asset.port and total == 1]
            else:
                result = adapter.renew_static_ip(sub_account_ids=[sub_id], timelen=DAYS_TIMELEN[order.billing_days])
                matches = [expiry for key, expiry in result.expires if str(key) == sub_id]
            # 查单必须证明整个周期已到账，而不只是子账号仍存在。
            baseline = max(line.expires_at, asset.expires_at or line.expires_at, order.confirmed_at or line.expires_at)
            if len(matches) != 1 or not matches[0] or matches[0] < baseline + timedelta(days=order.billing_days, minutes=-1):
                raise ValueError("上游未确认完整续费周期")
        except Exception as exc:
            _exception(db, order, f"上游续费结果未确认（{type(exc).__name__}）")
        else:
            settle_renewal(db, order, order.payment_status, confirmed_expiry=matches[0])
            asset.expires_at = matches[0]
            write_audit(db, actor, "renewal_verified", "order", order.id, f"原线路={line.id}; 到期={matches[0]}")
    db.commit()


def run_renewal(order_id):
    from app.db import SessionLocal
    with SessionLocal() as db:
        process_renewal(db, order_id)
