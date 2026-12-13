"""IP 资源池：入库、手动录入、批量粘贴、转发、分配。

重点不是 CRUD，而是四条业务规则：
1. (ip, port) 唯一——重复采购/重复粘贴不写重台账，批量导入里重复只计数不报错；
2. 采购成功自动入池，交付时回填"谁在用"，台账永远是真相；
3. 转发不改台账状态，同一 IP 只留一条生效转发；
4. 凭据加密，接口只回 has_credentials。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.ip_pool_routes import AssignIn, assign_asset, release_asset
from app.models import (
    AuditLog, CustomerLine,
    Customer, IpAsset, IpForward, Order, Product, Region, SystemLog, TransitVps, User,
)
from app.models.base import Base, utcnow
from app.services import ip_forward_service, ip_pool_service
from app.services.ip_pool_service import (
    IpPoolError, bulk_create_manual, create_manual_asset, list_assets,
    parse_bulk_lines, register_supplier_ip, segment_of,
)
from tests.test_transit_provision import FakePanel


@pytest.fixture
def db(monkeypatch):
    # 凭据加解密需要一个 32 字节 hex 密钥；测试里给固定值，不依赖本机 .env
    from app.core.config import get_settings
    monkeypatch.setattr(
        get_settings(), "supplier_secret_encryption_key",
        type("S", (), {"get_secret_value": lambda self: "a" * 64})(), raising=False,
    )
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    yield session
    session.close()


def _region(db):
    region = db.scalar(select(Region).where(Region.country_code == "US"))
    if region is None:
        region = Region(name="美国", country_code="US")
        db.add(region)
        db.flush()
    return region


def _vps(db, name="US-01"):
    vps = TransitVps(
        name=name, group_code="us", base_url="https://panel.example.com/abc",
        username="admin", connect_host="5.6.7.8",
        sni="yahoo.com", dest="yahoo.com:443", fingerprint="random",
        port_start=52000, port_end=52010, max_inbounds=10, is_enabled=True,
    )
    db.add(vps)
    db.flush()
    return vps


def _order(db):
    region = _region(db)
    product = Product(name="美国 社媒", product_type="社媒运营专线", price=Decimal(95),
                      billing_days=30, region_id=region.id, is_active=True,
                      is_in_stock=True, resource_category="social_media")
    user = User(username="buyer", password_hash="x", role="customer", display_name="买家")
    db.add_all([product, user])
    db.flush()
    customer = Customer(name="买家", email="b@x.com", user_id=user.id)
    db.add(customer)
    db.flush()
    order = Order(order_no="ORD-IP-1", customer_id=customer.id, product_id=product.id,
                  region_id=region.id, region_name=region.name, quantity=1, billing_days=30,
                  unit_price=Decimal(95), total_amount=Decimal(95), amount=Decimal(95),
                  status="pending_delivery", payment_status="paid", order_type="purchase")
    db.add(order)
    db.flush()
    return order, customer


def test_segment_is_slash_24():
    assert segment_of("96.62.83.49") == "96.62.83.0/24"
    assert segment_of("bad") is None


def test_parse_bulk_lines_reports_bad_rows():
    rows, errors = parse_bulk_lines(
        "1.2.3.4:1080:u:p\n\n# 注释\nbad-line\n5.6.7.8\t8080\n9.9.9.9,3128,user,pass"
    )
    assert [row["ip"] for row in rows] == ["1.2.3.4", "5.6.7.8", "9.9.9.9"]
    assert rows[1]["port"] == 8080 and rows[1]["username"] is None
    assert len(errors) == 1 and "bad-line" in errors[0]


def test_register_supplier_ip_is_idempotent(db):
    region = _region(db)
    first = register_supplier_ip(
        db, ip="1.2.3.4", port=1080, username="u", password="p", region_id=region.id,
        country_code="US", city_name="洛杉矶", supplier_id=None, source_ref="SUP-1",
        procurement_id=None, ip_type="social_media", expires_at=None,
    )
    second = register_supplier_ip(
        db, ip="1.2.3.4", port=1080, username="u", password="p", region_id=region.id,
        country_code="US", city_name="洛杉矶", supplier_id=None, source_ref="SUP-2",
        procurement_id=None, ip_type="social_media", expires_at=None,
    )
    db.commit()
    assert first is not None and second is None
    assert db.scalar(select(IpAsset).where(IpAsset.ip == "1.2.3.4")).segment == "1.2.3.0/24"
    # 同一个 IP 不同端口算不同资源
    third = register_supplier_ip(
        db, ip="1.2.3.4", port=1081, username="u", password="p", region_id=region.id,
        country_code="US", city_name=None, supplier_id=None, source_ref="SUP-3",
        procurement_id=None, ip_type=None, expires_at=None,
    )
    assert third is not None


def test_manual_asset_encrypts_credentials(db):
    asset = create_manual_asset(db, ip="8.8.8.8", port=1080, username="user1",
                               password="secret", country_code="US", city_name="纽约")
    db.commit()
    stored = db.get(IpAsset, asset.id)
    assert stored.encrypted_credentials and "secret" not in stored.encrypted_credentials
    assert ip_pool_service.decrypt_credentials(stored) == {"username": "user1", "password": "secret"}
    view = list_assets(db)["items"][0]
    assert view["has_credentials"] is True
    assert "secret" not in json.dumps(view, default=str)


def test_manual_asset_rejects_duplicate_and_bad_ip(db):
    create_manual_asset(db, ip="8.8.8.8", port=0, username=None, password=None,
                       country_code="US", city_name=None)
    db.commit()
    with pytest.raises(IpPoolError) as exc:
        create_manual_asset(db, ip="8.8.8.8", port=0, username=None, password=None,
                           country_code="US", city_name=None)
    assert exc.value.code == "DUPLICATE"
    with pytest.raises(IpPoolError) as exc2:
        create_manual_asset(db, ip="999.1.1.1", port=0, username=None, password=None,
                           country_code="US", city_name=None)
    assert exc2.value.code == "INVALID_IP"


def test_bulk_create_skips_duplicates_without_failing(db):
    create_manual_asset(db, ip="8.8.8.8", port=1080, username=None, password=None,
                       country_code="US", city_name=None)
    db.commit()
    rows, _errors = parse_bulk_lines("8.8.8.8:1080\n9.9.9.9:1080\n10.0.0.1")
    result = bulk_create_manual(db, rows=rows, country_code="US", city_name=None)
    db.commit()
    assert len(result["created"]) == 2
    assert result["skipped"] == ["8.8.8.8:1080"]
    assert result["failed"] == []


def test_filters_by_status_source_and_segment(db):
    create_manual_asset(db, ip="8.8.8.8", port=0, username=None, password=None,
                       country_code="US", city_name=None)
    region = _region(db)
    register_supplier_ip(db, ip="9.9.9.9", port=1080, username="u", password="p",
                        region_id=region.id, country_code="US", city_name=None,
                        supplier_id=None, source_ref="S1", procurement_id=None,
                        ip_type="static_residential", expires_at=None)
    db.commit()
    assert list_assets(db, source="manual")["total"] == 1
    assert list_assets(db, source="supplier")["total"] == 1
    assert list_assets(db, segment="9.9.9.0/24")["total"] == 1
    assert list_assets(db, keyword="8.8")["total"] == 1


def test_segment_is_usable_to_pick_manual_stock(db):
    """客户要的号段上游没有 → 手动录入后应能按号段挑出来分配。"""
    asset = create_manual_asset(db, ip="203.0.113.7", port=1080, username="u", password="p",
                                country_code="US", city_name="洛杉矶")
    db.commit()
    picked = ip_pool_service.claim_idle_asset(
        db, country_code="US", segment="203.0.113.0/24")
    assert picked is not None and picked.id == asset.id
    assert db.get(IpAsset, asset.id).status == "reserved"


def _patch_panel(monkeypatch, panel):
    monkeypatch.setattr(ip_forward_service, "XuiClient", lambda *a, **k: panel)


def test_forward_creates_inbound_and_marks_superseded(db, monkeypatch):
    asset = create_manual_asset(db, ip="1.2.3.4", port=1080, username="u", password="p",
                                country_code="US", city_name="洛杉矶")
    vps = _vps(db)
    db.commit()
    panel = FakePanel()
    _patch_panel(monkeypatch, panel)

    first = ip_forward_service.forward_asset(db, asset=asset, vps=vps)
    db.commit()
    assert first.status == "configured"
    assert first.node_link.startswith("vless://")
    socks = [item for item in panel.template["outbounds"] if item["protocol"] == "socks"]
    assert socks[0]["settings"]["servers"][0]["address"] == "1.2.3.4"
    assert socks[0]["settings"]["servers"][0]["users"] == [{"user": "u", "pass": "p"}]

    second = ip_forward_service.forward_asset(db, asset=asset, vps=vps)
    db.commit()
    db.refresh(first)
    assert first.status == "superseded"
    assert second.status == "configured"
    # 转发不改台账状态：它还空着，等分配
    assert db.get(IpAsset, asset.id).status == "idle"


def test_forward_restart_failure_keeps_record_failed(db, monkeypatch):
    from app.services.xui_client import XuiError

    asset = create_manual_asset(db, ip="1.2.3.4", port=1080, username="u", password="p",
                                country_code="US", city_name=None)
    vps = _vps(db)
    db.commit()
    panel = FakePanel()

    def boom():
        raise XuiError("重启 Xray 失败（/panel/xray/restartXrayService=404）", code="XUI_RESTART")

    panel.restart_xray = boom
    _patch_panel(monkeypatch, panel)

    with pytest.raises(Exception):
        ip_forward_service.forward_asset(db, asset=asset, vps=vps)
    # fail() 里已经 flush 过，记录可见（调用方 rollback 才是清掉）
    record = db.scalar(select(IpForward).order_by(IpForward.id.desc()))
    assert record.status == "failed"
    assert record.last_error_step == "重启 Xray"
    assert "XUI_RESTART" in (record.error_code or "")


def test_batch_forward_continues_after_single_failure(db, monkeypatch):
    first = create_manual_asset(db, ip="1.2.3.4", port=1080, username="u", password="p",
                                country_code="US", city_name=None)
    second = create_manual_asset(db, ip="2.3.4.5", port=1080, username="u", password="p",
                                country_code="US", city_name=None)
    vps = _vps(db)
    db.commit()
    calls: list[str] = []

    def fake_forward(_db, *, asset, vps, actor=None):
        calls.append(asset.ip)
        if asset.ip == "1.2.3.4":
            raise RuntimeError("面板 500")
        record = IpForward(asset_id=asset.id, transit_vps_id=vps.id, status="configured",
                           node_link="vless://ok")
        _db.add(record)
        _db.flush()
        return record

    monkeypatch.setattr(ip_forward_service, "forward_asset", fake_forward)
    result = ip_forward_service.batch_forward(
        db, asset_ids=[first.id, second.id], vps_id=vps.id)
    assert calls == ["1.2.3.4", "2.3.4.5"]
    assert result["succeeded"] == 1 and result["failed"] == 1
    assert [item["ok"] for item in result["results"]] == [False, True]


@pytest.mark.parametrize("expired", [False, True])
def test_refund_hold_requires_current_confirmation_and_audits_release(db, expired):
    """到期和退款都不能跳过核实；旧页面的二次确认也不能释放新归属。"""
    order, customer = _order(db)
    admin = User(username="reviewer", password_hash="x", role="admin", display_name="核实人")
    now = utcnow()
    line = CustomerLine(order_id=order.id, customer_id=customer.id, product_id=order.product_id,
                        node_id=1, started_at=now, expires_at=now + timedelta(days=30))
    db.add_all([admin, line])
    db.flush()
    asset = IpAsset(ip="192.0.2.21", order_id=order.id, line_id=line.id, customer_id=customer.id,
                    status="refund_hold", expires_at=now + timedelta(days=-1 if expired else 1))
    db.add_all([asset, IpAsset(ip="192.0.2.22", status="release_check")])
    db.commit()
    summary = ip_pool_service.assets_summary(db)
    assert summary["refund_hold"] == summary["release_check"] == 1
    view = list_assets(db, status="refund_hold")["items"]
    assert len(view) == 1 and view[0]["order_id"] == order.id and view[0]["line_id"] == line.id
    assert not ip_pool_service.release_for_line(db, line.id)
    with pytest.raises(HTTPException) as active:
        release_asset(asset.id, db, admin, True)
    assert active.value.status_code == 409
    line.status = "disabled"
    db.commit()
    with pytest.raises(HTTPException) as blocked:
        assign_asset(asset.id, AssignIn(customer_id=customer.id), db, admin)
    assert blocked.value.status_code == 409
    for confirmed, version in [(False, asset.updated_at), (True, asset.updated_at - timedelta(seconds=1))]:
        with pytest.raises(HTTPException) as conflict:
            release_asset(asset.id, db, admin, confirmed, version)
        assert conflict.value.status_code == 409 and asset.status == "refund_hold"
    result = release_asset(asset.id, db, admin, True, view[0]["updated_at"])
    assert result["status"] == ("disabled" if expired else "idle")
    assert asset.last_line_id == line.id and asset.customer_id is asset.line_id is asset.order_id is None
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "ip_asset_release")).one()
    assert audit.actor_id == admin.id and audit.resource_id == str(asset.id)
    assert f"订单={order.id}" in audit.detail and f"线路={line.id}" in audit.detail and "refund_hold" in audit.detail
    if not expired:
        assign_asset(asset.id, AssignIn(customer_id=customer.id), db, admin)
        with pytest.raises(HTTPException):
            release_asset(asset.id, db, admin, True)
        assert asset.customer_id == customer.id and asset.status == "in_use"


@pytest.mark.parametrize("status", ["refund_hold", "release_check", "disabled", "expired"])
def test_batch_and_retry_block_unavailable_asset_before_panel_call(db, monkeypatch, status):
    """旧转发记录重试曾绕过批量入口，不能再触发面板操作。"""
    vps = _vps(db)
    asset = IpAsset(ip="192.0.2.31", status="idle" if status == "expired" else status,
                    expires_at=utcnow() if status == "expired" else None)
    db.add(asset)
    db.flush()
    old = IpForward(asset_id=asset.id, transit_vps_id=vps.id, status="failed")
    db.add(old)
    db.commit()
    monkeypatch.setattr(ip_forward_service, "XuiClient", lambda *a, **kw: pytest.fail("不应访问面板"))
    result = ip_forward_service.batch_forward(db, asset_ids=[asset.id], vps_id=vps.id)
    assert result["failed"] == 1 and not result["results"][0]["ok"]
    with pytest.raises(ValueError):
        ip_forward_service.retry_forward(db, forward_id=old.id)
    assert db.scalars(select(IpForward)).all() == [old]


def test_assign_and_release(db):
    asset = create_manual_asset(db, ip="1.2.3.4", port=0, username=None, password=None,
                                country_code="US", city_name=None)
    _order_row, customer = _order(db)
    db.commit()
    ip_pool_service.mark_in_use(db, asset, customer_id=customer.id, order_id=None, line_id=None)
    db.commit()
    view = list_assets(db, status="in_use")["items"][0]
    assert view["customer_name"] == buyer_name(customer)
    ip_pool_service.release_for_line(db, line_id=None)
    db.commit()
    assert db.get(IpAsset, asset.id).status == "in_use"  # line_id 为空的不会被误释放


def buyer_name(customer):
    return customer.name


def test_purchase_registers_assets_and_delivery_marks_in_use(db, monkeypatch):
    """整条链路：采购返回 IP → 入池 → 交付 → 台账变成"使用中 + 客户"。"""
    from app.services import procurement_service
    from tests.test_transit_provision import FakeAccount, FakePanel as Panel

    order, customer = _order(db)
    region = _region(db)
    panel = Panel()
    monkeypatch.setattr(procurement_service, "auto_procurement_enabled", lambda _db: True)
    monkeypatch.setattr(procurement_service, "XuiClient", lambda *a, **k: panel, raising=False)
    from app.services import transit_service
    monkeypatch.setattr(transit_service, "XuiClient", lambda *a, **k: panel)
    _vps(db)
    from app.models import TransitRoute
    db.add(TransitRoute(country_code="US", group_code="us", is_enabled=True))

    class Result:
        order_number = "SUP-ORDER-9"
        accounts = [FakeAccount(ip="96.62.83.49", port=1080, username="u1", password="p1")]

    class Adapter:
        def buy_static_ip(self, **_kwargs):
            return Result()

    monkeypatch.setattr(procurement_service, "build_readonly_adapter", lambda *a, **k: Adapter())
    from app.models import Supplier
    db.add(Supplier(code="quanqiudaili", name="全球代理", adapter_type="readonly",
                    base_url="https://x", secret_ref="k"))
    db.commit()

    procurement_service.auto_procure_order(db, order)
    db.commit()

    asset = db.scalar(select(IpAsset).where(IpAsset.ip == "96.62.83.49"))
    assert asset is not None
    assert asset.source == "supplier" and asset.source_ref == "SUP-ORDER-9"
    assert asset.segment == "96.62.83.0/24"
    # 交付成功后回填使用方
    db.refresh(asset)
    assert asset.status == "in_use"
    assert asset.customer_id == customer.id
    assert asset.line_id is not None
    assert db.scalar(select(SystemLog).where(SystemLog.action == "assets_registered")) is not None


# ---------------------------------------------------------------- 到期看板必须是全池口径
def test_expiring_filter_and_summary_are_global(db):
    """到期看板从"按当页前端过滤"改成 SQL 过滤后，翻页不再改变数字。

    之前的实现：顶部数量 = 当页里 ≤7 天的条数，点进去也只过滤当页。
    50 条一页时运营会以为全池只有几条临期，实际可能几十条。
    """
    from datetime import timedelta

    def mk(ip, days):
        db.add(IpAsset(ip=ip, port=0, source="supplier", status="idle",
                       country_code="US", country_name="美国",
                       expires_at=None if days is None else datetime.now() + timedelta(days=days)))

    mk("10.0.0.1", 1)    # 临期
    mk("10.0.0.2", 6)    # 临期
    mk("10.0.0.3", 20)   # 不临期
    mk("10.0.0.4", -2)   # 已过期，也算临期
    mk("10.0.0.5", None)  # 不限期，不算
    db.commit()

    summary = ip_pool_service.assets_summary(db)
    assert summary["expiring_7"] == 3
    assert summary["expiring_3"] == 2  # 1 天内 + 已过期

    # 分页不影响计数：每页 2 条，翻两页拿到的总数和列表一致
    first = list_assets(db, expiring_days=7, page=1, page_size=2)
    second = list_assets(db, expiring_days=7, page=2, page_size=2)
    assert first["total"] == second["total"] == 3
    assert len(first["items"]) == 2 and len(second["items"]) == 1
    # 不限期和远处到期的都不该出现
    assert all(item["expires_at"] is not None for item in first["items"] + second["items"])


def test_facets_report_note_colors(db):
    """标签色分布给前端决定显示哪几枚筛选按钮，必须只统计真实存在且有值的。"""
    db.add_all([
        IpAsset(ip="10.1.0.1", port=0, source="supplier", status="idle", note_color="blue"),
        IpAsset(ip="10.1.0.2", port=0, source="supplier", status="idle", note_color="blue"),
        IpAsset(ip="10.1.0.3", port=0, source="supplier", status="idle", note_color="purple"),
        IpAsset(ip="10.1.0.4", port=0, source="supplier", status="idle", note_color=None),
    ])
    db.commit()
    colors = {item["value"]: item["count"] for item in ip_pool_service.distinct_facets(db)["note_colors"]}
    assert colors == {"blue": 2, "amber": 0, "green": 0, "purple": 1}


def test_set_note_color_rejects_unknown_value(db):
    """标签色白名单在服务层再挡一次：脚本/定时任务绕过了 FastAPI 校验也不能写脏值。"""
    asset = IpAsset(ip="10.2.0.1", port=0, source="supplier", status="idle")
    db.add(asset)
    db.commit()

    ip_pool_service.set_note_color(db, asset, "purple")
    db.commit()
    assert db.get(IpAsset, asset.id).note_color == "purple"

    ip_pool_service.set_note_color(db, asset, None)
    db.commit()
    assert db.get(IpAsset, asset.id).note_color is None

    with pytest.raises(IpPoolError):
        ip_pool_service.set_note_color(db, asset, "red")


def test_list_assets_filters_by_note_color(db):
    """标签色筛选必须真的进 WHERE。

    回归用例：这一行曾经漏写，参数透传了但列表没过滤，
    前端按钮高亮、结果没变，属于最难被发现的"静默失效"。
    """
    db.add_all([
        IpAsset(ip="10.3.0.1", port=0, source="supplier", status="idle", note_color="blue"),
        IpAsset(ip="10.3.0.2", port=0, source="supplier", status="idle", note_color="blue"),
        IpAsset(ip="10.3.0.3", port=0, source="supplier", status="idle", note_color="purple"),
        IpAsset(ip="10.3.0.4", port=0, source="supplier", status="idle", note_color=None),
    ])
    db.commit()

    blue = list_assets(db, note_color="blue")
    assert blue["total"] == 2
    assert {item["note_color"] for item in blue["items"]} == {"blue"}

    purple = list_assets(db, note_color="purple")
    assert purple["total"] == 1

    # 不传就不筛
    assert list_assets(db)["total"] == 4
