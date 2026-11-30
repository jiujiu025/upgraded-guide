"""已知缺陷固化用例：购买 → 采购 → 中转交付（运营/直播专线）链路。

这 4 个用例**断言的是当前的错误行为**，用来把缺陷钉住、防止被当成"偶发"忽略。
修好之后这些用例会失败——那时应该反过来改断言，而不是删掉它们。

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
    Customer, CustomerLine, Order, Procurement, Product, Region, RetailPriceRule,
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
def test_quantity_2_transit_retry_cannot_recover_missing_line(ctx, monkeypatch):
    """数量 2 + 第一条中转就失败 → 重试只补已有记录，第二条永远拿不到。"""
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
    with pytest.raises(Transi):
        provision_transit(session, order=order, accounts=[FakeAccount("1.1.1.1"), FakeAccount("2.2.2.2")],
                          country_code="US")
    assert len(panel.added) == 1
    monkeypatch.setattr(transit_service, "pick_vps", real_pick)

    # 第二轮（面板恢复）：重试只看已有记录
    endpoints = transit_service.retry_provision(session, order=order)

    # 疑点成立：只返回 1 条，第二条（2.2.2.2）永远不会被配置
    assert len(endpoints) == 1
    records = session.scalars(select(TransitProvision)).all()
    assert {r.line_index for r in records} == {1}, "line_index=2 从来没有记录"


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
def test_retry_provision_does_not_persist_new_records_before_delivery(ctx, monkeypatch):
    """retry_provision / provision_transit 内部只 flush 不 commit。

    调用方（后台重试任务）一旦抛异常，入站已建在面板上、本地记录却回滚，
    下次重试会用新端口再建一条 —— 面板上留下孤儿入站并占用端口配额。
    """
    session, order = ctx
    panel = FakePanel()
    _patch(monkeypatch, panel)
    order.quantity = 1
    session.commit()

    # 第一条建站成功，然后 simulate 调用方异常回滚
    provision_transit(session, order=order, accounts=[FakeAccount("3.3.3.3")], country_code="US")
    assert len(panel.added) == 1
    session.rollback()  # 等价于调用方没有 commit 就回滚

    assert session.scalar(select(TransitProvision)) is None
    # 面板上已有入站，本地没有记录 → 下一条会重新分配端口
    provision_transit(session, order=order, accounts=[FakeAccount("3.3.3.3")], country_code="US")
    assert len(panel.added) == 2
    assert panel.added[0]["port"] != panel.added[1]["port"]


# ---------------------------------------------------------------- 复现 4
def test_auto_procure_ignores_remaining_quantity_after_partial_success(ctx, monkeypatch):
    """采购记成功但只交付了 1 条（占位失败/循环中断），订单停在 partially_delivered，
    再次触发 auto_procure_order 直接返回成功记录，剩余数量永远不会补。
    """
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
    # 疑点成立：直接返回旧记录，没有补采第 2 条
    assert again.status == "succeeded"
    session.refresh(order)
    assert order.delivered_quantity == 1
    assert order.status == "partially_delivered"
