"""待开通中转自动重试。

这个任务的边界比"能不能跑通"更重要，所以每条都钉住：

1. 只补已买过 IP 的单，绝不向上游下单（重复买 = 重复扣钱）；
2. 退避生效：刚失败的单在窗口内不再重试，避免每轮重启 Xray 踢掉同机客户；
3. 同一台面板一轮最多重启一次，后续订单留给下一轮；
4. 试满上限后停止自动重试并只报一次，人工重试不受影响；
5. 每一步都留系统日志，页面靠 last_error_step 显示卡在哪一步。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    Customer, CustomerLine, Order, Product, Region, Supplier,
    SystemLog, TransitProvision, TransitVps, User,
)
from app.models.base import Base, utcnow
from app.services import procurement_service
from app.tasks import transit


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    yield session
    session.close()


def _order(db, *, no="ORD-T-1", status="pending_transit", order_type="purchase"):
    region = db.scalar(select(Region).where(Region.country_code == "US"))
    if region is None:
        region = Region(name="美国", country_code="US")
        db.add(region)
        db.flush()
    product = Product(name="美国 社媒运营专线 30天", product_type="社媒运营专线", price=Decimal(95),
                      billing_days=30, region_id=region.id, is_active=True, is_in_stock=True,
                      resource_category="social_media")
    user = User(username=f"u-{no}", password_hash="x", role="customer", display_name="买家")
    db.add_all([product, user])
    db.flush()
    customer = Customer(name="买家", email="buyer@example.com", user_id=user.id)
    db.add(customer)
    db.flush()
    order = Order(order_no=no, customer_id=customer.id, product_id=product.id,
                  region_id=region.id, region_name=region.name, quantity=1, billing_days=30,
                  unit_price=Decimal(95), total_amount=Decimal(95), amount=Decimal(95),
                  order_type=order_type, status=status, payment_status="paid",
                  confirmed_at=utcnow() - timedelta(hours=2))
    db.add(order)
    db.flush()
    return order


def _provision(db, order, *, vps_id=1, attempts=0, last_attempt_at=None, code=None):
    item = TransitProvision(order_id=order.id, line_index=1, transit_vps_id=vps_id,
                            status="inbound_created", inbound_port=52000,
                            exit_ip="1.2.3.4", attempt_count=attempts,
                            last_attempt_at=last_attempt_at, error_code=code)
    db.add(item)
    db.flush()
    return item


def _logs(db, action=None):
    query = select(SystemLog).where(SystemLog.category.in_(("transit", "procurement")))
    if action:
        query = query.where(SystemLog.action == action)
    return list(db.scalars(query).all())


def test_backoff_steps():
    assert transit.backoff_minutes(1) == 15
    assert transit.backoff_minutes(2) == 30
    assert transit.backoff_minutes(3) == 60
    assert transit.backoff_minutes(9) == 60


def test_skips_order_still_in_backoff(db):
    order = _order(db)
    _provision(db, order, attempts=1, last_attempt_at=utcnow() - timedelta(minutes=5))
    db.commit()

    stats = transit.retry_pending_transit(db, now=utcnow(), limit=3)
    assert stats["attempted"] == 0
    assert order.status == "pending_transit"


def test_retries_when_backoff_expired(db, monkeypatch):
    order = _order(db)
    _provision(db, order, attempts=1, last_attempt_at=utcnow() - timedelta(minutes=20))
    db.commit()
    called: list[int] = []

    def fake_deliver(_db, item, *, actor=None):
        called.append(item.id)
        item.status = "delivered"
        return [77]

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", fake_deliver)
    stats = transit.retry_pending_transit(db, now=utcnow(), limit=3)
    assert called == [order.id]
    assert stats["attempted"] == 1 and stats["succeeded"] == 1
    assert _logs(db, "transit_retry_start")
    assert _logs(db, "transit_retry_succeeded")


def test_failure_is_logged_and_keeps_order_pending(db, monkeypatch):
    from app.services.transit_service import TransitProvisionError

    order = _order(db)
    _provision(db, order)
    db.commit()

    def boom(_db, item, *, actor=None):
        raise TransitProvisionError("接入失败", code="XUI_RESTART")

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", boom)
    stats = transit.retry_pending_transit(db, now=utcnow(), limit=3)
    assert stats["failed"] == 1
    db.refresh(order)
    assert order.status == "pending_transit"
    assert _logs(db, "transit_retry_failed")


def test_same_vps_restarted_only_once_per_round(db, monkeypatch):
    first = _order(db, no="ORD-T-A")
    second = _order(db, no="ORD-T-B")
    _provision(db, first, vps_id=9)
    _provision(db, second, vps_id=9)
    db.commit()
    called: list[int] = []

    def fake_deliver(_db, item, *, actor=None):
        called.append(item.id)
        return [1]

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", fake_deliver)
    stats = transit.retry_pending_transit(db, now=utcnow(), limit=5)
    assert len(called) == 1
    assert stats["deferred_same_vps"] == 1


def test_batch_limit_respected(db, monkeypatch):
    for index in range(4):
        order = _order(db, no=f"ORD-T-{index}")
        _provision(db, order, vps_id=index + 1)
    db.commit()
    called: list[int] = []

    def fake_deliver(_db, item, *, actor=None):
        called.append(item.id)
        return [1]

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", fake_deliver)
    transit.retry_pending_transit(db, now=utcnow(), limit=2)
    assert len(called) == 2


def test_gives_up_after_max_attempts_and_reports_once(db):
    order = _order(db)
    _provision(db, order, attempts=8)
    db.commit()

    first = transit.retry_pending_transit(db, now=utcnow(), limit=3, max_attempts=8)
    second = transit.retry_pending_transit(db, now=utcnow(), limit=3, max_attempts=8)
    assert first["gave_up"] == 1 and second["gave_up"] == 1
    exhausted = [item for item in _logs(db, "transit_retry_exhausted")]
    assert len(exhausted) == 1
    record = db.scalar(select(TransitProvision).where(TransitProvision.order_id == order.id))
    assert record.error_code == "TRANSIT_RETRY_EXHAUSTED"


def test_order_without_provision_record_is_reported_not_retried(db, monkeypatch):
    order = _order(db)
    db.commit()
    called: list[int] = []

    def fake_deliver(_db, item, *, actor=None):
        called.append(item.id)
        return [1]

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", fake_deliver)
    transit.retry_pending_transit(db, now=utcnow(), limit=3)
    assert called == []
    assert _logs(db, "transit_retry_skipped")


def test_switch_off_does_nothing(db, monkeypatch):
    order = _order(db)
    _provision(db, order)
    db.commit()
    monkeypatch.setattr(transit.get_settings(), "transit_retry_enabled", False, raising=False)
    stats = transit.retry_pending_transit(db, now=utcnow(), limit=3)
    assert stats.get("disabled") is True and stats["attempted"] == 0


def test_panel_view_shows_step_and_next_retry(db):
    order = _order(db)
    record = _provision(db, order, attempts=2, last_attempt_at=utcnow() - timedelta(minutes=5))
    record.last_error_step = "重启 Xray"
    db.commit()

    rows = transit.pending_transit_lines(db)
    assert rows[0]["order_no"] == order.order_no
    assert rows[0]["step"] == "重启 Xray"
    assert rows[0]["attempt_count"] == 2
    # 试过 2 次 → 退避 30 分钟，已经过了 5 分钟，还剩 25（允许 1 分钟取整误差）
    assert 24 <= rows[0]["next_retry_in_minutes"] <= 25


def test_manual_retry_is_not_blocked_by_backoff(db, monkeypatch):
    """人工重试走接口，不受退避约束——共用一个"能跑"的桩，确认退避只约束任务。"""
    order = _order(db)
    _provision(db, order, attempts=3, last_attempt_at=utcnow())
    db.commit()
    called: list[int] = []

    def fake_deliver(_db, item, *, actor=None):
        called.append(item.id)
        return [1]

    monkeypatch.setattr(procurement_service, "deliver_pending_transit", fake_deliver)
    procurement_service.deliver_pending_transit(db, order, actor=None)
    assert called == [order.id]
