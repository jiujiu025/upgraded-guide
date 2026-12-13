"""已知缺陷固化用例：购买 → 采购 → 中转交付（运营/直播专线）链路。

覆盖中转部分成功、凭据缺失、事务边界和上游部分成交。

对应清单：docs/购买续费与专线链路缺陷清单-2026-11-30.md

跑法：
    ./.venv/Scripts/python.exe -m pytest tests/test_known_defects_purchase_chain.py -q
"""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    Customer, CustomerLine, IpAsset, Order, Procurement, Product, Region, RetailPriceRule,
    TransitProvision, TransitRoute, TransitVps, User,
)
from app.models.base import Base
from app.services import procurement_service, transit_service
from app.services.transit_service import TransitNotConfigured as Transi
from app.services.transit_service import provision_transit
from app.suppliers.base import PurchaseResult

# 测试环境需要一对可用的加密密钥，才能模拟"凭据正常留档"这条主路径
import os
os.environ.setdefault("SUPPLIER_SECRET_ENCRYPTION_KEY", "0" * 63 + "1")
os.environ.setdefault("SESSION_TOKEN_HASH_KEY", "k" * 32)


class FakeAccount:
    def __init__(self, ip="1.2.3.4", port=1080, username="u1", password="p1"):
        self.ip = ip
        self.host = ip
        self.port = port
        self.username = username
        self.password = password
        self.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=30)


class FakePanel:
    def __init__(self):
        self.template = {"outbounds": [{"tag": "direct", "protocol": "freedom"}],
                         "routing": {"rules": []}}
        self.inbounds = {}
        self.added = []
        self.saved = 0
        self.restarts = 0
        self._next = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_inbound(self, inbound_id):
        return self.inbounds.get(int(inbound_id))

    def used_ports(self):
        return {item["port"] for item in self.inbounds.values()}

    def add_inbound(self, payload):
        inbound = json.loads(json.dumps(payload))
        inbound["id"] = self._next
        self._next += 1
        self.inbounds[inbound["id"]] = inbound
        self.added.append(inbound)
        return {"id": inbound["id"]}

    def list_inbounds(self):
        return list(self.inbounds.values())

    def get_xray_template(self):
        return json.loads(json.dumps(self.template))

    def save_xray_template(self, config):
        self.template = json.loads(json.dumps(config))
        self.saved += 1

    def restart_xray(self):
        self.restarts += 1


@pytest.fixture()
def ctx():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    region = Region(name="美国", country_code="US")
    session.add(region)
    session.flush()
    user = User(username="buyer", password_hash="x", role="customer", display_name="买家")
    session.add(user)
    session.flush()
    customer = Customer(name="买家", email="buyer@example.com", user_id=user.id)
    product = Product(name="美国 社媒运营专线 30天", product_type="社媒运营专线", price=95,
                      billing_days=30, region_id=region.id, is_active=True, is_in_stock=True,
                      resource_category="social_media")
    session.add_all([customer, product])
    session.flush()
    order = Order(order_no="ORD-REPRO-1", customer_id=customer.id, product_id=product.id,
                  region_id=region.id, region_name=region.name, quantity=2, billing_days=30,
                  unit_price=Decimal(95), total_amount=Decimal(190), amount=Decimal(190),
                  status="pending_delivery", payment_status="paid", order_type="purchase")
    session.add(order)
    session.flush()
    vps = TransitVps(
        name="US-01", group_code="us", base_url="https://panel.example.com/abc",
        username="admin", encrypted_password=None, connect_host="5.6.7.8",
        reality_private_key="priv-key", reality_public_key="pub-key", reality_short_id="d816",
        sni="yahoo.com", dest="yahoo.com:443", fingerprint="random",
        port_start=52000, port_end=52010, max_inbounds=10, is_enabled=True,
    )
    session.add(vps)
    session.add(TransitRoute(country_code="US", group_code="us", is_enabled=True))
    session.commit()
    yield session, order
    session.close()
    engine.dispose()


def _patch(monkeypatch, panel):
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)


# ---------------------------------------------------------------- 复现 1 & 2
def test_quantity_2_transit_retry_recovers_missing_line(ctx, monkeypatch):
    """选机失败也必须保留未交付序号，管理员补开不能再买一次。"""
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)

    # 第一轮：第 1 条建好，第 2 条在建入站**之前**就失败（选机/凭据解密这类前置失败），
    # 所以 line_index=2 连 TransitProvision 记录都没有。
    from app.services.transit_service import TransitProvisionError

    calls = {"n": 0}
    real_pick = transit_service.pick_vps

    def flaky_pick(db, group_code, pinned_vps_id=None):
        calls["n"] += 1
        if calls["n"] == 2:
            # 第二次选机：机器还在，但拿到的已经是一台"刚被停用"的机器
            raise Transi("第 2 条拿不到可用机器")
        return real_pick(db, group_code, pinned_vps_id)

    monkeypatch.setattr(transit_service, "pick_vps", flaky_pick)
    purchases = []
    class Adapter:
        def buy_static_ip(self, **kwargs):
            purchases.append(kwargs)
            return PurchaseResult(order_number="UP-2", accounts=(FakeAccount("1.1.1.1"), FakeAccount("2.2.2.2")))
    monkeypatch.setattr(procurement_service, "build_readonly_adapter", lambda *a, **k: Adapter())
    monkeypatch.setattr(procurement_service, "auto_procurement_enabled", lambda db: True)
    record = procurement_service.auto_procure_order(session, order)
    assert order.status == "partially_delivered" and order.delivered_quantity == 1
    assert record.status == "awaiting_transit"
    assert len(panel.added) == 1
    monkeypatch.setattr(transit_service, "pick_vps", real_pick)

    created = procurement_service.deliver_pending_transit(session, order)
    assert len(created) == 1 and len(panel.added) == 2 and len(purchases) == 1
    assert order.status == "delivered" and order.delivered_quantity == 2
    records = session.scalars(select(TransitProvision)).all()
    assert {r.line_index for r in records} == {1, 2}
    assets = session.scalars(select(IpAsset)).all()
    assert len(assets) == 2 and all(a.status == "in_use" for a in assets)
    assert {a.line_id for a in assets} == {r.line_id for r in records}


class _Boom(Exception):
    pass


def test_retry_loses_exit_ip_when_encryption_key_missing(ctx, monkeypatch):
    """出口账密只在密钥配置好的时候才加密留档；没配密钥 → 重试提示"缺少出口凭据"。"""
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)
    order.quantity = 1
    session.commit()

    # 模拟"加密密钥未配置"：_remember_exit_credentials 静默跳过
    monkeypatch.setattr(transit_service, "_remember_exit_credentials", lambda *a, **k: None)

    real_add = panel.add_inbound

    def boom(payload):
        raise _Boom("panel down")

    panel.add_inbound = boom
    with pytest.raises(Exception):
        provision_transit(session, order=order, accounts=[FakeAccount("9.9.9.9")], country_code="US")

    panel.add_inbound = real_add
    from app.services.transit_service import TransitNotConfigured
    with pytest.raises(TransitNotConfigured) as excinfo:
        transit_service.retry_provision(session, order=order)
    assert "缺少出口凭据" in str(excinfo.value)


# ---------------------------------------------------------------- 复现 3
def test_retry_keeps_inbound_after_save_failure_and_outer_rollback(ctx, monkeypatch):
    """后台交付边界必须保存面板已经创建的入站，否则重试会占用第二个端口。"""
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)
    session.autoflush = False
    order.quantity = 1
    order.status = "pending_transit"
    transit_service.prepare_transit(session, order, [FakeAccount("3.3.3.3")])
    session.commit()

    def fail_save(config):
        raise transit_service.XuiError("模拟模板保存失败")

    with monkeypatch.context() as patch:
        patch.setattr(panel, "save_xray_template", fail_save)
        with pytest.raises(transit_service.TransitProvisionError):
            procurement_service.deliver_pending_transit(session, order)
    session.rollback()
    record = session.scalars(select(TransitProvision)).one()
    assert record.attempt_count == 1 and record.inbound_id == panel.added[0]["id"]
    assert record.inbound_port == panel.added[0]["port"] and record.status == "inbound_created"
    created = procurement_service.deliver_pending_transit(session, order)
    assert created == [record.line_id] and record.attempt_count == 2 and record.status == "configured"
    assert len(panel.added) == 1


def test_restore_only_matching_historical_purchase_then_block_refunded_retry(ctx, monkeypatch):
    """旧单可能根本没生成中转记录，不能仅凭 IP 相同就占用另一笔采购。"""
    from app.services.ip_pool_service import encrypt_credentials
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)
    order.quantity, order.status = 1, "pending_transit"
    ip = "192.0.2.10"
    purchase = Procurement(order_id=order.id, line_index=0, external_order_no="UP-10", status="awaiting_transit",
                           response_payload=json.dumps([{"ip": ip, "port": 1080}]))
    session.add(purchase)
    session.flush()
    asset = IpAsset(ip=ip, port=1080, procurement_id=purchase.id, source_ref="OTHER",
                    encrypted_credentials=encrypt_credentials(ip, 1080, "user", "test"))
    session.add(asset)
    session.commit()
    with pytest.raises(transit_service.TransitNotConfigured):
        procurement_service.deliver_pending_transit(session, order)
    assert not panel.added and not session.scalar(select(TransitProvision))
    asset.source_ref = purchase.external_order_no
    session.commit()
    assert procurement_service.deliver_pending_transit(session, order) == [asset.line_id]
    assert asset.status == "in_use" and asset.order_id == order.id
    order.status = order.payment_status = "refunded"
    order.refunded_quantity = 1
    session.commit()
    with pytest.raises(ValueError):
        procurement_service.deliver_pending_transit(session, order)
    assert len(panel.added) == 1 and session.query(CustomerLine).count() == 1


# ---------------------------------------------------------------- 复现 4
def test_auto_procure_requires_manual_check_after_short_supply(ctx, monkeypatch):
    """上游短供只能交付确认的部分，余量转人工，不能把原订单再采购一遍。"""
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)

    class Adapter:
        def buy_static_ip(self, **_k):
            # 买了 2 个，但上游只返回了 1 个（超卖/部分成交），或第 2 个入库失败
            return PurchaseResult(order_number="UP-1", accounts=(FakeAccount("1.1.1.1"),))

    monkeypatch.setattr(procurement_service, "build_readonly_adapter", lambda *a, **k: Adapter())
    settings = procurement_service.get_settings()
    monkeypatch.setattr(settings, "supplier_auto_procurement_enabled", True, raising=False)

    procurement_service.auto_procure_order(session, order)
    session.refresh(order)
    # 只交付了 1 条，订单停在部分交付
    assert order.status == "partially_delivered"
    assert order.delivered_quantity == 1

    again = procurement_service.auto_procure_order(session, order)
    # 上游结果不完整不能算成功，也不能按原数量自动再买。
    assert again.status == "manual" and again.error_code == "PARTIAL_RESULT"
    session.refresh(order)
    assert order.delivered_quantity == 1
    assert order.status == "partially_delivered"
