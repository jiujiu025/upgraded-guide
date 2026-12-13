import time
from collections import defaultdict
import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import require_roles
from app.core.timeutil import SHANGHAI, local_date_of, local_day_range_utc
from app.db import get_db
from app.models import (
    Customer, Order, PaymentChannelAcceptance, PaymentChannelConfig, PaymentOrder, PaymentRefund, Product,
    SalesCommissionEntry, User, WalletAccount, WalletTransaction,
)
from app.services.audit_service import write_audit
from app.services.ip_pool_service import hold_refunded_assets
from app.models.entities import CustomerLine, Procurement, UndeliveredRefund
from app.services.refund_service import RefundEvent
from app.services.payment_acceptance_service import (
    acceptance_view, channel_types_key, enable_blockers, online_limit_cents, status_summary, valid_acceptance,
)
from app.services.payment_gateway import (
    PAYMENT_API_URL, PaymentGatewayError, config_for_update, create_provider_payment,
    decrypt_secret, encrypt_secret, new_payment_order_values, verify_signature,
)
from app.services.procurement_service import (
    run_auto_procure_in_background, run_upgrade_transit_in_background,
)
from app.services.order_service import (
    CREDIT_APPROVED, active_payment_order, is_payable_order, notify_order_parties,
    rollback_renewal_extension, rollback_upgrade, settle_upgrade,
)
from app.services.renewal_service import check_before_payment, run_renewal, start_renewal
from app.tasks.notify import notify_admins
from app.services.wallet_service import (
    accrue_sales_commission, apply_wallet_delta, money_to_cents,
    reverse_sales_commission,
)


router = APIRouter(tags=["财务中心与钱包"])


class OfflineRechargeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: int = Field(gt=0)
    amount_cents: int = Field(gt=0, le=10000000)
    idempotency_key: str = Field(min_length=16, max_length=100)
    remark: str = Field(min_length=2, max_length=500)


class PaymentConfigIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    merchant_id: str = Field(min_length=1, max_length=80)
    secret: str | None = Field(default=None, min_length=8, max_length=500)
    channel_types: list[str] = Field(min_length=1, max_length=8)
    min_amount_cents: int = Field(ge=100, le=10000000)
    max_amount_cents: int = Field(ge=100, le=10000000)
    online_enabled: bool = False


class OnlinePaymentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_cents: int | None = Field(default=None, gt=0, le=10000000)
    payment_type: str = Field(min_length=2, max_length=30)
    idempotency_key: str = Field(min_length=16, max_length=100)


class IdempotencyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    idempotency_key: str = Field(min_length=16, max_length=100)


class OfflineOrderPaymentIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    confirmed_received: bool
    external_reference: str = Field(min_length=2, max_length=100)
    remark: str = Field(min_length=2, max_length=500)


class CreditApprovalIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=2, max_length=500)
    amount_cents: int = Field(gt=0)


class RefundIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    scope: Literal["full", "undelivered"] = "full"
    expected_quantity: int | None = Field(default=None, gt=0)
    expected_amount_cents: int | None = Field(default=None, gt=0)
    refund_already_completed: bool
    reason: str = Field(min_length=2, max_length=500)
    external_reference: str | None = Field(default=None, max_length=120)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _amount(cents: int) -> str:
    whole, fraction = divmod(abs(int(cents)), 100)
    return f"{'-' if cents < 0 else ''}¥{whole}.{fraction:02d}"


def _payment_order_view(item: PaymentOrder, customer_name: str | None = None) -> dict:
    return {
        "id": item.id, "out_trade_no": item.out_trade_no, "user_id": item.user_id,
        "customer_name": customer_name, "purpose": item.purpose, "order_id": item.order_id,
        "amount_cents": item.amount_cents, "channel": item.channel, "provider_type": item.provider_type,
        "status": item.status, "platform_trade_no": item.platform_trade_no,
        "created_at": item.created_at, "paid_at": item.paid_at, "expires_at": item.expires_at,
    }


def _require_scoped_order(db: Session, user: User, order_id: int) -> tuple[Order, Customer]:
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    customer = db.get(Customer, order.customer_id) if order else None
    if not order or not customer:
        raise HTTPException(status_code=404, detail="订单不存在")
    if user.role != "customer" or customer.user_id != user.id or customer.is_deleted:
        raise HTTPException(status_code=404, detail="订单不存在")
    return order, customer


CLOSED_ORDER_STATUSES = {"cancelled", "refunding", "refunded"}


def _record_paid_order(db: Session, payment_order: PaymentOrder, customer: Customer, actor: User | None) -> str:
    """记账并把订单推进到已付。返回升级单需要补中转时回 upgrade。"""
    if not payment_order.order_id:
        return "paid"
    order = db.get(Order, payment_order.order_id)
    if not order:
        payment_order.status = "manual_review"
        return "paid"
    if order.source_type == "resource_pool":
        payment_order.status = "manual_review"
        return "paid"
    if order.status in CLOSED_ORDER_STATUSES:
        # 迟到回调：订单已被取消或已退款，钱却到了。不能把订单改回已付款（会出现
        # "取消了又变成已付"），也不能给续费单延线路，一律转人工退款。
        payment_order.status = "manual_review"
        notify_admins(
            db,
            "已收到付款但订单已关闭",
            (
                f"支付单 {payment_order.out_trade_no}（{payment_order.amount_cents / 100:.2f} 元）"
                f"回调成功，但订单 {order.order_no} 当前状态为 {order.status}。"
                "订单未推进，请到财务页面核对并退款或人工确认。"
            ),
            "finance",
            marker=f"PAY-CLOSED-ORDER:{payment_order.out_trade_no}",
        )
        return "paid"
    if order.order_type == "renewal":
        start_renewal(db, order, "paid", callback=True)
    elif order.order_type == "upgrade":
        # 在线付款与回调之间原线路可能已过期或退款。保留渠道到账凭证，阻止再次付款。
        try:
            settle_upgrade(db, order, "paid")
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            payment_order.status = "manual_review"
            notify_admins(db, "升级款已到账，原线路待核对", f"订单 {order.order_no}：{exc.detail}。请核实收款与线路权益。",
                          "finance", marker=f"升级款核对:{order.id}")
            return "manual_review"
        accrue_sales_commission(db, payment_order, customer, actor.id if actor else None)
        return "upgrade"
    else:
        order.status = "paid"
        order.payment_status = "paid"
    accrue_sales_commission(db, payment_order, customer, actor.id if actor else None)
    return "paid"


def _create_online_order(db: Session, user: User, payment_order: PaymentOrder, payment_type: str) -> dict:
    config = config_for_update(db)
    if not config.online_enabled:
        raise HTTPException(status_code=409, detail="在线收款尚未启用，管理员需先完成支付通道配置与验收")
    if payment_type not in (config.channel_types or []):
        raise HTTPException(status_code=422, detail="该支付方式未在商户后台确认开通")
    if not config.encrypted_secret or not config.merchant_id:
        raise HTTPException(status_code=409, detail="支付通道尚未完整配置")
    # 只做过本地闭环验收时按沙箱上限收款，跑通真实支付后自动放开。
    acceptance = valid_acceptance(db, config)
    limit = online_limit_cents(config, acceptance)
    if int(payment_order.amount_cents) > limit:
        raise HTTPException(
            status_code=422,
            detail=(
                f"当前单笔线上收款上限 {limit / 100:.2f} 元"
                + ("（仅完成本地闭环验收；跑通一笔真实支付并登记 live 验收后可放开）"
                   if acceptance is not None and acceptance.mode == "simulated" else "")
            ),
        )
    db.commit()
    try:
        url = create_provider_payment(config, payment_order, payment_type, user.role)
    except PaymentGatewayError as exc:
        payment_order.status = "manual_review" if exc.code in {
            "PAYMENT_TIMEOUT_UNKNOWN", "PAYMENT_INVALID_RESPONSE", "PAYMENT_CONNECTION_FAILED", "PAYMENT_HTTP_ERROR",
        } else "failed"
        db.commit()
        raise HTTPException(status_code=502, detail=exc.message) from exc
    payment_order.payment_url = url
    try:
        db.commit()
    except Exception:
        db.rollback()
        orphan = db.get(PaymentOrder, payment_order.id)
        if orphan and orphan.status == "pending":
            orphan.status = "manual_review"
            db.commit()
        raise HTTPException(status_code=503, detail="支付请求已发送但本地状态保存失败，请联系管理员核查，勿重复支付")
    return {"payment_order": _payment_order_view(payment_order), "payment_url": url}


@router.get("/admin/finance/summary")
def admin_finance_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("super_admin", "admin")),
):
    today = datetime.now(SHANGHAI).date()
    end_day = date_to or today
    start_day = date_from or (end_day - timedelta(days=29))
    if end_day < start_day or (end_day - start_day).days > 89:
        raise HTTPException(status_code=422, detail="统计区间最多 90 天")
    # 与财务导出共用同一套换算，否则同一个月在概览页和 CSV 里会差一天。
    start_utc, end_utc = local_day_range_utc(start_day, end_day)

    payments = db.scalars(select(PaymentOrder).where(
        PaymentOrder.paid_at >= start_utc, PaymentOrder.paid_at < end_utc,
        PaymentOrder.status.in_({"paid", "refunded"}),
    )).all()
    refunds = db.scalars(select(RefundEvent).where(
        RefundEvent.created_at >= start_utc, RefundEvent.created_at < end_utc,
        RefundEvent.status == "completed",
    )).all()
    commissions = db.scalars(select(SalesCommissionEntry).where(
        SalesCommissionEntry.created_at >= start_utc, SalesCommissionEntry.created_at < end_utc,
    )).all()
    customers = db.execute(select(Customer.created_at).where(
        Customer.user_id.is_not(None), Customer.created_at >= start_utc, Customer.created_at < end_utc,
    )).all()
    sales = db.execute(select(User.created_at).where(
        User.role == "sales", User.created_at >= start_utc, User.created_at < end_utc,
    )).all()

    buckets: dict[str, dict] = defaultdict(lambda: {
        "cash_received_cents": 0, "recharge_cents": 0, "sales_cents": 0,
        "refund_cents": 0, "commission_cents": 0, "new_customers": 0, "new_sales": 0,
    })
    for item in payments:
        day_key = local_date_of(item.paid_at).isoformat()
        bucket = buckets[day_key]
        if item.purpose == "wallet_recharge":
            bucket["recharge_cents"] += item.amount_cents
        elif item.purpose == "order_payment":
            bucket["sales_cents"] += item.amount_cents
        if item.channel in {"online", "offline"}:
            bucket["cash_received_cents"] += item.amount_cents
    for item in refunds:
        day_key = local_date_of(item.created_at).isoformat()
        bucket = buckets[day_key]
        bucket["refund_cents"] += item.amount_cents
        payment = db.get(PaymentOrder, item.payment_order_id)
        if payment and payment.purpose == "order_payment":
            bucket["sales_cents"] -= item.amount_cents
        if item.channel in {"online", "offline"}:
            bucket["cash_received_cents"] -= item.amount_cents
    for entry in commissions:
        day_key = local_date_of(entry.created_at).isoformat()
        buckets[day_key]["commission_cents"] += entry.amount_cents
    for created_at, in customers:
        day_key = local_date_of(created_at).isoformat()
        buckets[day_key]["new_customers"] += 1
    for created_at, in sales:
        day_key = local_date_of(created_at).isoformat()
        buckets[day_key]["new_sales"] += 1

    daily = [{"date": (start_day + timedelta(days=index)).isoformat(), **buckets[(start_day + timedelta(days=index)).isoformat()]}
             for index in range((end_day - start_day).days + 1)]
    aggregate = {key: sum(day[key] for day in daily) for key in daily[0] if key != "date"}
    today_values = buckets[today.isoformat()]
    # 佣金列表必须与上方汇总同区间：之前是全时段累计，同一页面出现两个口径。
    # 条件写在 join 里（不是 where），这样区间内没有佣金的销售仍然列出来显示 0。
    commission_rows = db.execute(
        select(User.id, User.display_name, func.coalesce(func.sum(SalesCommissionEntry.amount_cents), 0))
        .outerjoin(SalesCommissionEntry, and_(
            SalesCommissionEntry.sales_id == User.id,
            SalesCommissionEntry.created_at >= start_utc,
            SalesCommissionEntry.created_at < end_utc,
        ))
        .where(User.role == "sales")
        .group_by(User.id, User.display_name)
        .order_by(User.display_name)
    ).all()
    recent_rows = db.execute(select(PaymentOrder, User.display_name).join(User, User.id == PaymentOrder.user_id)
                             .order_by(PaymentOrder.created_at.desc()).limit(80)).all()
    return {
        "date_from": start_day.isoformat(), "date_to": end_day.isoformat(),
        "totals": aggregate,
        "today": today_values,
        "daily": daily,
        "sales_commissions": [{"sales_id": row[0], "display_name": row[1], "net_cents": int(row[2])}
                              for row in commission_rows],
        "recent_payments": [_payment_order_view(row[0], row[1]) for row in recent_rows],
    }


@router.get("/admin/finance/accounts")
def search_finance_accounts(
    q: str = Query(min_length=1, max_length=120),
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("super_admin", "admin")),
):
    keyword = q.strip()
    if not keyword:
        return []
    query = select(User, Customer, WalletAccount).outerjoin(Customer, Customer.user_id == User.id).outerjoin(
        WalletAccount, WalletAccount.user_id == User.id,
    ).where(User.role.in_({"customer", "sales"}), User.is_active.is_(True))
    pattern = f"%{keyword}%"
    query = query.where(or_(User.display_name.ilike(pattern), User.username.ilike(pattern), User.phone.ilike(pattern),
                            Customer.name.ilike(pattern), Customer.phone.ilike(pattern), Customer.email.ilike(pattern)))
    rows = db.execute(query.order_by(User.display_name).limit(30)).all()
    return [{
        "user_id": user.id, "role": user.role, "role_label": "客户" if user.role == "customer" else "销售 / 代理",
        "username": user.username, "display_name": customer.name if customer else user.display_name,
        "phone": customer.phone if customer else user.phone, "balance_cents": wallet.balance_cents if wallet else 0,
    } for user, customer, wallet in rows]


@router.post("/admin/finance/offline-recharges", status_code=201)
def create_offline_recharge(
    payload: OfflineRechargeIn,
    db: Session = Depends(get_db),
    actor: User = Depends(require_roles("super_admin", "admin")),
):
    target = db.scalar(select(User).where(User.id == payload.user_id, User.role.in_({"customer", "sales"}), User.is_active.is_(True)))
    customer = db.scalar(select(Customer).where(Customer.user_id == payload.user_id, Customer.is_deleted.is_(False)))
    if not target or (target.role == "customer" and not customer):
        raise HTTPException(status_code=404, detail="客户或销售账号不存在或不可用")
    idem = f"offline-recharge:{actor.id}:{payload.idempotency_key}"
    existing = db.scalar(select(PaymentOrder).where(PaymentOrder.idempotency_key == idem))
    if existing:
        if existing.user_id != target.id or existing.amount_cents != payload.amount_cents or existing.purpose != "wallet_recharge":
            raise HTTPException(status_code=409, detail="充值幂等键已被其他请求使用")
        return _payment_order_view(existing, customer.name if customer else target.display_name)
    now = _now_utc()
    item = PaymentOrder(
        out_trade_no=f"OFF{now.strftime('%Y%m%d%H%M%S')}{uuid4().hex[:10].upper()}",
        idempotency_key=idem, user_id=target.id, purpose="wallet_recharge", amount_cents=payload.amount_cents,
        channel="offline", status="paid", paid_at=now,
    )
    try:
        db.add(item)
        db.flush()
        apply_wallet_delta(db, target.id, payload.amount_cents, "offline_recharge", f"payment:{idem}",
                           actor.id, item.id, remark=payload.remark)
        write_audit(db, actor, "offline_recharge", "wallet", target.id,
                    f"充值金额分={payload.amount_cents}; 收款账号角色={target.role}; 凭证备注={payload.remark}")
        db.commit()
        db.refresh(item)
        return _payment_order_view(item, customer.name if customer else target.display_name)
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(PaymentOrder).where(PaymentOrder.idempotency_key == idem))
        if existing:
            if existing.user_id != target.id or existing.amount_cents != payload.amount_cents or existing.purpose != "wallet_recharge":
                raise HTTPException(status_code=409, detail="充值幂等键已被其他请求使用")
            return _payment_order_view(existing, customer.name if customer else target.display_name)
        raise
    except Exception:
        db.rollback()
        raise


@router.get("/admin/finance/payment-config")
def get_payment_config(db: Session = Depends(get_db), _: User = Depends(require_roles("super_admin"))):
    config = db.get(PaymentChannelConfig, 1)
    return {
        "merchant_id": (config.merchant_id or "") if config else "", "secret_configured": bool(config.encrypted_secret) if config else False,
        "channel_types": (config.channel_types or []) if config else [], "min_amount_cents": config.min_amount_cents if config else 100,
        "max_amount_cents": config.max_amount_cents if config else 10000000, "online_enabled": config.online_enabled if config else False,
        "sandbox_verified": bool(config.verified_at) if config else False, "verified_at": config.verified_at if config else None,
        "provider_url": PAYMENT_API_URL,
        # 验收状态：能不能开、为什么不能开、开了以后单笔能收多少
        "acceptance": status_summary(db, config),
        "acceptance_history": [acceptance_view(item) for item in db.scalars(
            select(PaymentChannelAcceptance).order_by(PaymentChannelAcceptance.id.desc()).limit(10)
        ).all()],
    }


@router.put("/admin/finance/payment-config")
def update_payment_config(
    payload: PaymentConfigIn,
    db: Session = Depends(get_db),
    actor: User = Depends(require_roles("super_admin")),
):
    if payload.max_amount_cents < payload.min_amount_cents:
        raise HTTPException(status_code=422, detail="单笔上限不能小于单笔下限")
    if any(not value.strip() or len(value) > 30 for value in payload.channel_types):
        raise HTTPException(status_code=422, detail="支付方式编码无效")
    config = config_for_update(db)
    merchant_changed = config.merchant_id != payload.merchant_id.strip()
    secret_changed = payload.secret is not None and payload.secret != ""
    previous_types = channel_types_key(config)
    config.merchant_id = payload.merchant_id.strip()
    config.channel_types = sorted(set(value.strip() for value in payload.channel_types))
    config.min_amount_cents = payload.min_amount_cents
    config.max_amount_cents = payload.max_amount_cents
    if secret_changed:
        try:
            config.encrypted_secret = encrypt_secret(payload.secret)
        except PaymentGatewayError as exc:
            raise HTTPException(status_code=503, detail=exc.message) from exc
    # 商户号、密钥、支付方式任一变化，之前的验收都不再代表当前配置，必须重跑。
    if merchant_changed or secret_changed or previous_types != channel_types_key(config):
        config.verified_at = None
        config.online_enabled = False
    blockers = enable_blockers(db, config) if payload.online_enabled else []
    config.online_enabled = bool(payload.online_enabled) and not blockers
    write_audit(db, actor, "payment_config_update", "payment_channel", 1,
                f"商户号已配置; 支付方式={','.join(config.channel_types)}; 线上收款={'启用' if config.online_enabled else '关闭'}")
    # 先落库再报错：换过密钥就必须立刻关闭收款，不能因为"顺手点了开启"整单回滚，
    # 否则界面上的密钥已经换了、开关却还是开着的旧状态，谁也说不清该信哪个。
    db.commit()
    if blockers:
        raise HTTPException(
            status_code=409,
            detail="配置已保存，但线上收款仍为关闭：" + "；".join(blockers),
        )
    return {"ok": True, "secret_configured": bool(config.encrypted_secret), "online_enabled": config.online_enabled,
            "sandbox_verified": bool(config.verified_at), "acceptance": status_summary(db, config)}


@router.post("/admin/finance/payment-config/health")
def check_payment_api(db: Session = Depends(get_db), actor: User = Depends(require_roles("super_admin"))):
    config = db.get(PaymentChannelConfig, 1)
    if not config or not config.merchant_id or not config.encrypted_secret:
        return {"status": "not_configured", "message": "商户号或密钥尚未配置；未发送任何凭据", "elapsed_ms": 0}
    started = time.perf_counter()
    # 超时保持 6 秒：本机实测走代理约 2 秒、直连约 4.2 秒，压到 4 秒会把
    # 慢一点的正常网络误判成超时。前端 axios 是 10 秒，这里留足余量。
    # 不传 trust_env：各部署环境是否挂代理差异太大，硬编码直连反而更慢。
    try:
        with httpx.Client(timeout=6, follow_redirects=False) as client:
            response = client.get(PAYMENT_API_URL, headers={"Accept": "application/json"})
        elapsed = int((time.perf_counter() - started) * 1000)
        reachable = response.status_code < 500
        status = "reachable" if reachable else "provider_error"
        message = "官方支付 API 域名可连接；本检查不验证商户密钥、支付方式或真实收款能力" if reachable else "支付 API 返回服务端错误；未验证商户密钥"
        code = response.status_code
    except httpx.TimeoutException:
        elapsed = int((time.perf_counter() - started) * 1000)
        status = "timeout"
        message = "连接官方支付 API 超时；未发送商户凭据。请确认这台服务器能直接出网访问 pay.suisuizhifu.com"
        code = None
    except httpx.HTTPError:
        elapsed = int((time.perf_counter() - started) * 1000)
        status, message, code = "connection_failed", "无法连接官方支付 API；未发送商户凭据", None
    write_audit(db, actor, "payment_api_connectivity_check", "payment_channel", 1,
                f"状态={status}; HTTP={code or '无响应'}; 耗时={elapsed}ms")
    db.commit()
    return {"status": status, "message": message, "http_status": code,
            "elapsed_ms": elapsed, "credential_validated": False}


@router.get("/wallet")
def wallet_home(db: Session = Depends(get_db), user: User = Depends(require_roles("customer", "sales"))):
    account = db.scalar(select(WalletAccount).where(WalletAccount.user_id == user.id))
    transactions = db.scalars(select(WalletTransaction).where(
        WalletTransaction.wallet_account_id == account.id if account else WalletTransaction.id == -1,
    ).order_by(WalletTransaction.created_at.desc()).limit(50)).all()
    payments = db.scalars(select(PaymentOrder).where(PaymentOrder.user_id == user.id)
                          .order_by(PaymentOrder.created_at.desc()).limit(30)).all()
    if user.role == "customer":
        customer = db.scalar(select(Customer).where(Customer.user_id == user.id, Customer.is_deleted.is_(False)))
        customer_id = customer.id if customer else -1
        pending_query = select(Order).where(Order.customer_id == customer_id)
    else:
        # 销售可查看名下订单，但钱包永远不能替客户付款。
        pending_query = select(Order).where(False)
    pending_orders = db.scalars(pending_query.where(Order.payment_status == "unpaid", Order.status.in_({"pending_payment", "renewal"}), Order.source_type != "resource_pool")
                                .order_by(Order.created_at.desc()).limit(100)).all()
    config = db.get(PaymentChannelConfig, 1)
    return {
        "balance_cents": account.balance_cents if account else 0,
        "payment_options": {
            "online_enabled": bool(config and config.online_enabled),
            "channel_types": (config.channel_types or []) if config else [],
            "min_amount_cents": config.min_amount_cents if config else 100,
            "max_amount_cents": config.max_amount_cents if config else 10000000,
        },
        "transactions": [{"id": item.id, "type": item.transaction_type, "amount_cents": item.amount_cents,
                          "balance_after_cents": item.balance_after_cents, "remark": item.remark,
                          "created_at": item.created_at, "order_id": item.order_id} for item in transactions],
        "payments": [_payment_order_view(item) for item in payments],
        "pending_orders": [{"id": item.id, "order_no": item.order_no, "product_name": item.product_name,
                            "total_cents": money_to_cents(item.total_amount), "created_at": item.created_at,
                            "order_type": item.order_type,
                            "can_pay_online": item.payment_method == "online" or item.order_type == "renewal"} for item in pending_orders],
    }


@router.post("/wallet/recharges", status_code=201)
def create_online_recharge(payload: OnlinePaymentIn, db: Session = Depends(get_db), user: User = Depends(require_roles("customer", "sales"))):
    if payload.amount_cents is None:
        raise HTTPException(status_code=422, detail="请输入充值金额")
    config = config_for_update(db)
    if not config.online_enabled:
        raise HTTPException(status_code=409, detail="在线充值通道尚未启用")
    limit = online_limit_cents(config, valid_acceptance(db, config))
    if not config.min_amount_cents <= payload.amount_cents <= limit:
        raise HTTPException(status_code=422, detail=f"充值金额超出单笔限额（当前上限 {limit / 100:.2f} 元）")
    idem = f"online-recharge:{user.id}:{payload.idempotency_key}"
    existing = db.scalar(select(PaymentOrder).where(PaymentOrder.idempotency_key == idem))
    if existing:
        if existing.payment_url:
            return {"payment_order": _payment_order_view(existing), "payment_url": existing.payment_url}
        raise HTTPException(status_code=409, detail="该充值请求已受理或待人工核查，请勿重复提交")
    item = PaymentOrder(**new_payment_order_values(user.id, "wallet_recharge", payload.amount_cents, "online"))
    item.idempotency_key = idem
    item.provider_type = payload.payment_type
    db.add(item)
    try:
        db.flush()
        return _create_online_order(db, user, item, payload.payment_type)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise


@router.post("/wallet/orders/{order_id}/pay-balance")
def pay_order_with_balance(order_id: int, payload: IdempotencyIn, background_tasks: BackgroundTasks, db: Session = Depends(get_db), user: User = Depends(require_roles("customer"))):
    order, customer = _require_scoped_order(db, user, order_id)
    if order.source_type == "resource_pool":
        raise HTTPException(status_code=409, detail="资源池订单支付功能尚未启用")
    prior = db.scalar(select(PaymentOrder).where(PaymentOrder.order_id == order.id, PaymentOrder.status == "paid"))
    if prior:
        return {"status": "paid", "order_id": order.id, "amount_cents": prior.amount_cents}
    online_pending = db.scalar(select(PaymentOrder.id).where(
        PaymentOrder.order_id == order.id, PaymentOrder.channel == "online",
        PaymentOrder.status.in_({"pending", "manual_review"}),
    ))
    if online_pending:
        raise HTTPException(status_code=409, detail="订单已有在线支付请求待确认，请先核对支付状态")
    if not is_payable_order(order):
        raise HTTPException(status_code=409, detail="订单当前状态不能进行余额支付")
    renewal_check = check_before_payment(db, order)
    amount_cents = money_to_cents(order.total_amount)
    payment = PaymentOrder(**new_payment_order_values(user.id, "order_payment", amount_cents, "balance", order.id, customer.sales_id))
    payment.status = "paid"
    payment.paid_at = _now_utc()
    payment.idempotency_key = f"balance-order:{order.id}"
    db.add(payment)
    try:
        db.flush()
        apply_wallet_delta(db, user.id, -amount_cents, "order_payment", f"balance-order:{order.id}",
                           user.id, payment.id, order.id, f"订单 {order.order_no} 余额支付")
        if order.order_type == "renewal":
            start_renewal(db, order, "paid", checked=renewal_check)
        elif order.order_type == "upgrade":
            settle_upgrade(db, order, "paid")
            # 中转到后台去配：要重启面板，别让支付响应等十几秒
            background_tasks.add_task(run_upgrade_transit_in_background, order.id)
        else:
            order.status = "paid"
            order.payment_status = "paid"
        accrue_sales_commission(db, payment, customer, user.id)
        write_audit(db, user, "wallet_order_payment", "order", order.id,
                    f"金额分={amount_cents}; 类型={order.order_type}; 佣金比例=15%")
        db.commit()
        # 采购要调上游（最慢 10 秒），放后台跑，别让客户以为支付卡住了
        if order.order_type == "purchase":
            background_tasks.add_task(run_auto_procure_in_background, order.id)
        elif order.status == "renewal_pending":
            background_tasks.add_task(run_renewal, order.id)
        return {"status": order.status, "order_id": order.id, "amount_cents": amount_cents}
    except IntegrityError:
        db.rollback()
        prior = db.scalar(select(PaymentOrder).where(PaymentOrder.order_id == order.id, PaymentOrder.status == "paid"))
        if prior:
            return {"status": "paid", "order_id": order.id, "amount_cents": prior.amount_cents}
        raise HTTPException(status_code=409, detail="余额支付正在处理，请刷新后核对状态")
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:
        db.rollback()
        raise


@router.post("/wallet/orders/{order_id}/pay-online", status_code=201)
def pay_order_online(order_id: int, payload: OnlinePaymentIn, db: Session = Depends(get_db), user: User = Depends(require_roles("customer"))):
    order, customer = _require_scoped_order(db, user, order_id)
    if order.source_type == "resource_pool":
        raise HTTPException(status_code=409, detail="资源池订单支付功能尚未启用")
    if not is_payable_order(order):
        raise HTTPException(status_code=409, detail="订单当前状态不能进行在线支付")
    check_before_payment(db, order)
    existing = db.scalar(select(PaymentOrder).where(
        PaymentOrder.order_id == order.id, PaymentOrder.status.in_({"pending", "manual_review"}),
    ))
    if existing:
        if existing.status == "pending" and existing.user_id == user.id and existing.payment_url:
            return {"payment_order": _payment_order_view(existing), "payment_url": existing.payment_url}
        raise HTTPException(status_code=409, detail="在线支付订单待核查，请勿重复提交")
    amount_cents = money_to_cents(order.total_amount)
    config = config_for_update(db)
    if not config.min_amount_cents <= amount_cents <= config.max_amount_cents:
        raise HTTPException(status_code=422, detail="订单金额超出支付通道单笔限额")
    payment = PaymentOrder(**new_payment_order_values(user.id, "order_payment", amount_cents, "online", order.id, customer.sales_id))
    payment.idempotency_key = f"online-order:{order.id}:{payload.idempotency_key}"
    payment.provider_type = payload.payment_type
    db.add(payment)
    try:
        db.flush()
        return _create_online_order(db, user, payment, payload.payment_type)
    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise


@router.get("/payments/suisui/notify")
async def suisui_payment_notify(request: Request, response: Response, db: Session = Depends(get_db)):
    pairs = request.query_params.multi_items()
    parameters = dict(pairs)
    if len(parameters) != len(pairs):
        return Response(content="fail", media_type="text/plain", status_code=400)
    config = db.get(PaymentChannelConfig, 1)
    if not config or not config.encrypted_secret or not config.merchant_id:
        return Response(content="fail", media_type="text/plain", status_code=503)
    try:
        secret = decrypt_secret(config.encrypted_secret)
    except PaymentGatewayError:
        return Response(content="fail", media_type="text/plain", status_code=503)
    if not verify_signature(parameters, secret) or parameters.get("pid") != config.merchant_id:
        return Response(content="fail", media_type="text/plain", status_code=403)
    out_trade_no = parameters.get("out_trade_no", "")
    candidate = db.scalar(select(PaymentOrder).where(PaymentOrder.out_trade_no == out_trade_no))
    if not candidate:
        return Response(content="fail", media_type="text/plain", status_code=404)
    order = None
    if candidate.purpose == "order_payment" and candidate.order_id:
        order = db.scalar(select(Order).where(Order.id == candidate.order_id).with_for_update().execution_options(populate_existing=True))
    item = db.scalar(select(PaymentOrder).where(PaymentOrder.id == candidate.id).with_for_update().execution_options(populate_existing=True))
    if not item:
        return Response(content="fail", media_type="text/plain", status_code=404)
    if item.status in {"paid", "refunded"}:
        return Response(content="success", media_type="text/plain")
    try:
        amount = Decimal(parameters.get("money", "")) * 100
    except InvalidOperation:
        return Response(content="fail", media_type="text/plain", status_code=400)
    if not amount.is_finite() or amount != amount.to_integral_value() or int(amount) != item.amount_cents:
        item.status = "manual_review"
        db.commit()
        return Response(content="success", media_type="text/plain")
    if item.provider_type and parameters.get("type") != item.provider_type:
        item.status = "manual_review"
        db.commit()
        return Response(content="success", media_type="text/plain")
    if parameters.get("trade_status") != "TRADE_SUCCESS":
        return Response(content="success", media_type="text/plain")
    if item.status not in {"pending", "manual_review"} or (item.expires_at and item.expires_at < _now_utc()):
        item.status = "manual_review"
        db.commit()
        return Response(content="success", media_type="text/plain")
    item.status = "paid"
    item.platform_trade_no = parameters.get("trade_no", "")[:100] or None
    item.paid_at = _now_utc()
    paid_ok = False
    if item.purpose == "wallet_recharge":
        apply_wallet_delta(db, item.user_id, item.amount_cents, "online_recharge",
                           f"payment:{item.idempotency_key}", None, item.id, remark="在线充值到账")
    elif item.purpose == "order_payment":
        customer = db.get(Customer, order.customer_id) if order else None
        if (not customer or customer.is_deleted or customer.user_id != item.user_id
                or not is_payable_order(order) or order.source_type == "resource_pool"):
            item.status = "manual_review"
        else:
            settled = _record_paid_order(db, item, customer, None)
            paid_ok = settled != "manual_review"
            # 在线支付回调没有登录用户，按系统动作记一条到账审计
            write_audit(db, None, "payment_notify", "order", order.id,
                        f"在线支付到账；金额分={item.amount_cents}; 平台单号={item.platform_trade_no or '无'}")
    db.commit()
    # 在线支付到账后也要自动开通：回调不能等上游（支付平台有超时重试），
    # 这里起一个后台线程去采购，失败由 procurements 记下来转人工。
    if paid_ok and order is not None and order.order_type == "purchase":
        asyncio.create_task(asyncio.to_thread(run_auto_procure_in_background, order.id))
    if paid_ok and order is not None and order.status == "renewal_pending":
        asyncio.create_task(asyncio.to_thread(run_renewal, order.id))
    # 升级单到账后要配中转：同样不能在回调里等（支付平台会超时重试）
    if paid_ok and order is not None and settled == "upgrade":
        asyncio.create_task(asyncio.to_thread(run_upgrade_transit_in_background, order.id))
    return Response(content="success", media_type="text/plain")


def _offline_target(db: Session, order_id: int) -> tuple[Order, Customer]:
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update().execution_options(populate_existing=True))
    if not order or order.source_type == "resource_pool":
        raise HTTPException(status_code=404, detail="订单不存在或来源不支持线下收款登记")
    if active_payment_order(db, order.id) or db.scalar(select(PaymentOrder.id).where(
        PaymentOrder.order_id == order.id, PaymentOrder.status.in_(("paid", "refunded")),
    )):
        raise HTTPException(status_code=409, detail="订单已有收款或待核查的支付记录，请先核对")
    customer = db.get(Customer, order.customer_id)
    if not customer or customer.is_deleted or not customer.user_id:
        raise HTTPException(status_code=409, detail="请先为客户补建登录账号")
    if money_to_cents(order.total_amount) <= 0:
        raise HTTPException(status_code=409, detail="订单金额异常，请核对")
    return order, customer


@router.post("/admin/finance/orders/{order_id}/approve-credit")
def approve_credit(order_id: int, payload: CreditApprovalIn, background_tasks: BackgroundTasks,
                   db: Session = Depends(get_db), actor: User = Depends(require_roles("super_admin", "admin"))):
    order, customer = _offline_target(db, order_id)
    if (order.payment_method != "contact_manager" or order.payment_status != "unpaid"
            or order.status not in {"pending_confirm", "renewal"} or order.renewal_completed_at
            or payload.amount_cents != money_to_cents(order.total_amount)):
        raise HTTPException(status_code=409, detail="订单状态或金额已变化，不能批准赊账")
    account = db.get(User, customer.user_id)
    product = db.get(Product, order.product_id)
    if not account or not account.is_active or account.role != "customer" or not product or not product.is_active:
        raise HTTPException(status_code=409, detail="客户账号或产品已不可用，请核对后再审批")
    order.payment_status = CREDIT_APPROVED
    order.confirmed_at = _now_utc()
    if order.order_type == "purchase":
        order.status = "pending_delivery"
    elif order.order_type == "upgrade":
        settle_upgrade(db, order, CREDIT_APPROVED)
    elif order.order_type == "renewal":
        start_renewal(db, order, CREDIT_APPROVED)
    else:
        raise HTTPException(status_code=409, detail="订单类型不支持赊账")
    write_audit(db, actor, "approve_credit", "order", order.id,
                f"批准赊账金额分={payload.amount_cents}; 原因={payload.reason}")
    notify_order_parties(db, customer, order, "订单已批准赊账",
                         f"订单 {order.order_no} 已批准先交付，待收款 {_amount(payload.amount_cents)}。", "order")
    db.commit()
    if order.order_type == "purchase":
        background_tasks.add_task(run_auto_procure_in_background, order.id)
    elif order.order_type == "upgrade":
        background_tasks.add_task(run_upgrade_transit_in_background, order.id)
    elif order.status == "renewal_pending":
        background_tasks.add_task(run_renewal, order.id)
    return {"order_id": order.id, "status": order.status, "payment_status": order.payment_status}


@router.post("/admin/finance/orders/{order_id}/offline-payment")
def record_offline_order_payment(order_id: int, payload: OfflineOrderPaymentIn, background_tasks: BackgroundTasks, db: Session = Depends(get_db), actor: User = Depends(require_roles("super_admin", "admin"))):
    if not payload.confirmed_received:
        raise HTTPException(status_code=409, detail="必须确认线下款项已实际到账")
    order, customer = _offline_target(db, order_id)
    credit = order.payment_status == CREDIT_APPROVED and order.payment_method == "contact_manager"
    waiting = order.status == "pending_confirm" and order.payment_method == "contact_manager" and order.payment_status == "unpaid"
    if order.status in CLOSED_ORDER_STATUSES or not (credit or waiting or is_payable_order(order)):
        raise HTTPException(status_code=409, detail="订单当前状态不能登记收款")
    amount = money_to_cents(order.total_amount)
    item = PaymentOrder(**new_payment_order_values(customer.user_id, "order_payment", amount, "offline", order.id, order.assigned_sales_id or customer.sales_id))
    item.idempotency_key = f"offline-order:{order.id}"
    item.status = "paid"
    item.paid_at = _now_utc()
    item.platform_trade_no = payload.external_reference.strip()
    db.add(item)
    try:
        db.flush()
        if credit:
            # 赊账审批时已启动履约，核销只能改收款状态，不能再续一次或重启采购。
            order.payment_status = "manually_confirmed"
        elif order.order_type == "renewal":
            start_renewal(db, order, "manually_confirmed")
        elif order.order_type == "upgrade":
            settle_upgrade(db, order, "manually_confirmed")
            background_tasks.add_task(run_upgrade_transit_in_background, order.id)
        else:
            order.status = "paid"
            order.payment_status = "manually_confirmed"
        accrue_sales_commission(db, item, customer, actor.id)
        write_audit(db, actor, "offline_order_payment", "order", order.id,
                    f"线下收款金额分={amount}; 凭证={payload.external_reference}; 备注={payload.remark}")
        db.commit()
        # 线下收款（对公/微信转账）是最常见的收款方式，必须和余额、在线收款一样自动开通。
        # 否则销售单收到钱后停在 paid，客户拿到的是「已付款但没有线路」，还得人工再点一次。
        # 采购开关关着时 auto_procure_order 会静默返回 None，不会误扣上游余额。
        if order.order_type == "purchase" and not credit:
            background_tasks.add_task(run_auto_procure_in_background, order.id)
        elif order.status == "renewal_pending" and not credit:
            background_tasks.add_task(run_renewal, order.id)
        return _payment_order_view(item, customer.name)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="已登记或正在登记，请刷新后核对") from exc
    except Exception:
        db.rollback()
        raise


def _undelivered_amount(payment, order, quantity):
    return int((Decimal(payment.amount_cents) * quantity / order.quantity).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@router.get("/admin/finance/orders/{order_id}/refund-preview")
def refund_preview(order_id: int, db: Session = Depends(get_db), actor: User = Depends(require_roles("super_admin", "admin"))):
    order = db.get(Order, order_id)
    payment = db.scalar(select(PaymentOrder).where(PaymentOrder.order_id == order_id,
        PaymentOrder.purpose == "order_payment", PaymentOrder.status == "paid").order_by(PaymentOrder.paid_at.desc()))
    if not order or not payment or order.source_type == "resource_pool":
        raise HTTPException(409, "没有可退款的实际收款记录")
    refunded = db.scalar(select(func.sum(RefundEvent.amount_cents)).where(RefundEvent.payment_order_id == payment.id)) or 0
    missing = order.quantity - order.delivered_quantity - order.refunded_quantity
    partial = order.order_type == "purchase" and not refunded and 0 < missing < order.quantity
    return {"channel": payment.channel, "remaining_cents": payment.amount_cents - refunded,
            "missing": missing if partial else 0,
            "undelivered_cents": _undelivered_amount(payment, order, missing) if partial else 0}


@router.post("/admin/finance/orders/{order_id}/refund")
def record_completed_refund(order_id: int, payload: RefundIn, db: Session = Depends(get_db),
                            actor: User = Depends(require_roles("super_admin", "admin")), background_tasks: BackgroundTasks = None):
    if not payload.refund_already_completed:
        raise HTTPException(status_code=409, detail="此入口只登记已实际完成的退款，不会发起转账或调用支付平台")
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update().execution_options(populate_existing=True))
    if not order or order.source_type == "resource_pool":
        raise HTTPException(status_code=404, detail="订单不存在或来源不支持退款登记")
    payment = db.scalar(select(PaymentOrder).where(
        PaymentOrder.order_id == order.id, PaymentOrder.purpose == "order_payment", PaymentOrder.status == "paid",
    ).order_by(PaymentOrder.paid_at.desc()))
    if not payment:
        raise HTTPException(status_code=409, detail="未找到已收款记录，不能登记退款")
    if db.scalar(select(PaymentRefund.id).where(PaymentRefund.payment_order_id == payment.id)):
        raise HTTPException(status_code=409, detail="该收款已登记退款")
    if order.status == "renewal_pending":
        raise HTTPException(status_code=409, detail="续费结果尚未确认，请先核查上游")
    prior = db.scalar(select(UndeliveredRefund).where(UndeliveredRefund.payment_order_id == payment.id))
    partial = payload.scope == "undelivered"
    remaining = payment.amount_cents - (prior.amount_cents if prior else 0)
    missing = order.quantity - order.delivered_quantity - order.refunded_quantity
    if partial:
        if (order.order_type != "purchase" or prior or missing <= 0 or not order.delivered_quantity
                or order.status not in {"partially_delivered", "pending_transit"}):
            raise HTTPException(status_code=409, detail="仅部分交付的普通购买订单可退未交付部分")
        amount = _undelivered_amount(payment, order, missing)
        if payload.expected_quantity != missing or not 0 < amount < remaining or payload.expected_amount_cents != amount:
            raise HTTPException(status_code=409, detail="未交付数量或退款金额已变化，请刷新核对")
    else:
        amount = remaining
        if prior and payload.expected_amount_cents is None:
            raise HTTPException(status_code=409, detail="已退过未交付部分，请确认剩余实收金额")
    if amount <= 0 or payload.expected_amount_cents not in (None, amount):
        raise HTTPException(status_code=409, detail="实际可退金额已变化，请刷新核对")
    if db.scalar(select(Procurement.id).where(Procurement.order_id == order.id, Procurement.status == "pending")):
        raise HTTPException(status_code=409, detail="采购结果尚未确定，请先核对采购状态")
    if payment.channel != "balance" and not payload.external_reference:
        raise HTTPException(status_code=422, detail="线下或在线退款需填写外部退款凭证号")
    customer = db.get(Customer, order.customer_id)
    if not customer:
        raise HTTPException(status_code=409, detail="订单客户不存在")
    refund_cls = UndeliveredRefund if partial else PaymentRefund
    refund = refund_cls(
        payment_order_id=payment.id, amount_cents=amount, channel=payment.channel,
        external_reference=payload.external_reference, reason=payload.reason, actor_user_id=actor.id,
        status="completed",
    )
    db.add(refund)
    try:
        db.flush()
        if payment.channel == "balance":
            apply_wallet_delta(db, payment.user_id, amount, "order_refund",
                               f"refund:{payment.id}" + (":partial" if partial else ""),
                               actor.id, payment.id, order.id, payload.reason)
        if not partial:
            payment.status = "refunded"
        order.status = order.payment_status = "partially_refunded" if partial else "refunded"
        rollback_note = ""
        if order.order_type == "purchase":
            order.refunded_quantity = order.refunded_quantity + missing if partial else order.quantity
            # 退款后不可再补开，资源保持占位直到管理员核对上游与旧连接。
            line_ids = []
            if not partial:
                for line in db.scalars(select(CustomerLine).where(
                    CustomerLine.order_id == order.id, CustomerLine.customer_id == order.customer_id,
                ).with_for_update().execution_options(populate_existing=True)):
                    line_ids.append(line.id)
                    if line.status == "deleted":
                        continue
                    line.status = "disabled"
                    line.suspended_reason = "原购买订单已全额退款"
                    line.suspended_at = _now_utc()
            hold_refunded_assets(db, order, line_ids=line_ids)
            notify_admins(db, "订单退款后请核对资源", f"订单 {order.order_no} 已退款 {_amount(amount)}，请核对停用结果和资源去向。",
                          "finance")
        elif order.order_type == "renewal":
            line = rollback_renewal_extension(db, order)
            rollback_note = f"; 已回退线路天数={order.billing_days}" if line else "; 线路存在后续续费记录，天数需人工核对"
        elif order.order_type == "upgrade":
            # 升级单退款必须把线路切回原产品，否则客户既拿回差价又保住升级。
            line = rollback_upgrade(db, order)
            rollback_note = ("; 已把线路切回升级前的产品" if line
                             else "; 升级单缺少原产品记录或线路已被再次升级，产品线需人工核对")
        reverse_sales_commission(db, payment, actor.id, f"订单退款冲销佣金：{payload.reason}"[:500], net_cents=remaining - amount)
        write_audit(db, actor, "order_refund_completed", "order", order.id,
                    f"退款金额分={amount}; 范围={payload.scope}; 渠道={payment.channel}; 外部凭证={payload.external_reference or '余额退回'}; 原因={payload.reason}{rollback_note}")
        db.commit()
        if order.order_type == "purchase" and not partial and background_tasks is not None:
            from app.services.transit_service import stop_refunded_lines
            background_tasks.add_task(stop_refunded_lines, order.id)
        return {"status": order.status, "order_id": order.id, "amount_cents": amount}
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="退款已登记或正在处理，请刷新核对") from exc
    except Exception:
        db.rollback()
        raise
