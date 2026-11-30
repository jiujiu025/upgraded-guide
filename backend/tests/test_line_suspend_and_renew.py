"""线路停用 / 复效与「停用中续费自动恢复」的回归用例。

业务口径（2026-11-30 玖夜确认）：
- 线路可以被管理员**停用**（不再删线路，保留 IP / 节点 / 中转记录）；
- 停用中的线路**客户照样能续费**，收款成功后线路**自动恢复 active**，
  不需要管理员再点一次"恢复"；
- 停用不等于过期：到期任务不碰停用线路，停用线路到期后也不会被翻成 expired。
"""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import hash_password
from app.db import get_db
from app.main import app
from app.models import (
    Customer, CustomerLine, Node, Notification, Order, Product, Region, RetailPriceRule, User, WalletAccount,
)
from app.models.base import Base, utcnow
from app.services.order_service import settle_renewal
from app.services.registration_service import registration_rate_limiter
from app.tasks.lines import expire_lines

CUSTOMER_PASSWORD = "Customer_123456"
ADMIN_PASSWORD = "Admin_123456"


@pytest.fixture()
def api():
    registration_rate_limiter.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()

    region = Region(name="美国", country_code="US")
    db.add(region)
    db.flush()
    admin = User(username="admin", password_hash=hash_password(ADMIN_PASSWORD), role="admin", display_name="管理员")
    customer_user = User(username="customer_a", password_hash=hash_password(CUSTOMER_PASSWORD),
                         role="customer", display_name="客户 A")
    db.add_all([admin, customer_user])
    db.flush()
    customer = Customer(name="客户 A", email="a@example.com", user_id=customer_user.id)
    product = Product(name="美国静态住宅", product_type="静态住宅", price=100, billing_days=30,
                      region_id=region.id, is_active=True, is_in_stock=True,
                      resource_category="static_residential")
    node = Node(name="美国节点", server="1.2.3.4", port=1080, protocol="socks5", region_id=region.id,
                health_status="healthy")
    db.add_all([customer, product, node])
    db.flush()
    db.add(RetailPriceRule(resource_category="static_residential", country_code="US",
                           billing_days=30, unit_price=100, source_version="test"))
    line = CustomerLine(customer_id=customer.id, node_id=node.id, product_id=product.id,
                        static_ip="1.2.3.4", started_at=utcnow() - timedelta(days=10),
                        expires_at=utcnow() + timedelta(days=20), status="active")
    db.add(line)
    db.add(WalletAccount(user_id=customer_user.id, balance_cents=100000, currency="CNY"))
    db.commit()

    def override_db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    client = TestClient(app)
    client.db = db
    client.line = line
    yield client
    registration_rate_limiter.clear()
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_admin_can_suspend_and_customer_sees_reason(api):
    headers = login(api, "admin", ADMIN_PASSWORD)
    response = api.post(f"/api/admin/lines/{api.line.id}/suspend",
                        json={"reason": "上游机房回收该 IP"}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "disabled"
    assert body["suspended_reason"] == "上游机房回收该 IP"
    assert body["is_usable"] is False
    assert body["life_state"] == "valid"   # 停用 ≠ 过期

    # 客户侧同样看得到状态与原因
    customer_headers = login(api, "customer_a", CUSTOMER_PASSWORD)
    lines = api.get("/api/customer/lines", headers=customer_headers).json()
    assert lines[0]["status"] == "disabled"
    assert lines[0]["suspended_reason"] == "上游机房回收该 IP"
    assert lines[0]["is_usable"] is False


def test_suspend_requires_reason(api):
    headers = login(api, "admin", ADMIN_PASSWORD)
    response = api.post(f"/api/admin/lines/{api.line.id}/suspend", json={"reason": ""}, headers=headers)
    assert response.status_code == 422


def test_suspended_line_cannot_be_suspend_twice_or_resumed_when_expired(api):
    headers = login(api, "admin", ADMIN_PASSWORD)
    assert api.post(f"/api/admin/lines/{api.line.id}/suspend",
                    json={"reason": "欠费"}, headers=headers).status_code == 200
    # 已停用再停用：幂等返回，不报错也不改原因
    again = api.post(f"/api/admin/lines/{api.line.id}/suspend",
                     json={"reason": "另一个原因"}, headers=headers)
    assert again.status_code == 200
    assert again.json()["suspended_reason"] == "欠费"

    # 已到期但停用的线路不允许"恢复"，必须先续费
    api.db.expire_all()
    line = api.db.get(CustomerLine, api.line.id)
    line.expires_at = utcnow() - timedelta(days=1)
    api.db.commit()
    resumed = api.post(f"/api/admin/lines/{api.line.id}/resume", json={}, headers=headers)
    assert resumed.status_code == 409
    assert "先续费" in resumed.json()["detail"]


def test_renewing_suspended_line_auto_restores_it(api):
    """核心口径：停用中的线路续费 → 收款 → 自动恢复 active。"""
    admin_headers = login(api, "admin", ADMIN_PASSWORD)
    customer_headers = login(api, "customer_a", CUSTOMER_PASSWORD)

    assert api.post(f"/api/admin/lines/{api.line.id}/suspend",
                    json={"reason": "欠费停机"}, headers=admin_headers).status_code == 200

    api.db.expire_all()
    original_expiry = api.db.get(CustomerLine, api.line.id).expires_at

    # 停用线路可以正常建续费单
    renewal = api.post(f"/api/customer/lines/{api.line.id}/renew",
                       json={"billing_days": 30, "payment_method": "balance"}, headers=customer_headers)
    assert renewal.status_code == 200, renewal.text
    assert renewal.json()["status"] == "pending_payment"

    paid = api.post(f"/api/wallet/orders/{renewal.json()['id']}/pay-balance",
                    json={"idempotency_key": "suspend-renew-0001"}, headers=customer_headers)
    assert paid.status_code == 200, paid.text

    api.db.expire_all()
    line = api.db.get(CustomerLine, api.line.id)
    assert line.status == "active", "续费后必须自动恢复使用"
    assert line.expires_at == original_expiry + timedelta(days=30)
    # 停用痕迹清掉，避免客户侧继续显示"已停用：欠费停机"
    assert line.suspended_reason is None
    assert line.suspended_at is None

    # 客户收到"已恢复使用"的说明
    notes = api.db.scalars(select(Notification).where(
        Notification.category == "renewal")).all()
    assert any("恢复使用" in item.content for item in notes)


def test_expire_task_does_not_touch_disabled_line(api):
    """停用线路到期后不能被时间任务翻成 expired —— 否则"停用"就丢了，而且
    客户续费时 settle_renewal 之外没人知道它本来是停用的。"""
    api.db.expire_all()
    line = api.db.get(CustomerLine, api.line.id)
    line.status = "disabled"
    line.suspended_reason = "违规"
    line.expires_at = utcnow() - timedelta(days=1)
    api.db.commit()

    result = expire_lines(api.db, now=utcnow())
    assert result["expired"] == 0
    api.db.expire_all()
    line = api.db.get(CustomerLine, api.line.id)
    assert line.status == "disabled"
    assert line.suspended_reason == "违规"


def test_settle_renewal_does_not_resurrect_pending_transit(api):
    """待配中转不能被续费顺手拉成 active：中转没配好时宣称可用是错的。"""
    api.db.expire_all()
    line = api.db.get(CustomerLine, api.line.id)
    line.status = "pending_transit"
    api.db.commit()

    order = Order(order_no="ORD-RENEW-PT-1", customer_id=line.customer_id, product_id=line.product_id,
                  region_id=line.product_id, quantity=1, billing_days=30, unit_price=100,
                  total_amount=100, amount=100, status="pending_payment", payment_status="unpaid",
                  order_type="renewal", renewal_line_id=line.id)
    api.db.add(order)
    api.db.commit()

    settle_renewal(api.db, order, "paid")
    api.db.commit()
    api.db.expire_all()
    assert api.db.get(CustomerLine, line.id).status == "pending_transit"


def test_admin_resume_works_and_notifies(api):
    headers = login(api, "admin", ADMIN_PASSWORD)
    api.post(f"/api/admin/lines/{api.line.id}/suspend", json={"reason": "误停"}, headers=headers)
    resumed = api.post(f"/api/admin/lines/{api.line.id}/resume", json={"reason": "误操作，恢复"},
                       headers=headers)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "active"
    assert resumed.json()["suspended_reason"] is None
    api.db.expire_all()
    assert api.db.get(CustomerLine, api.line.id).suspended_reason is None
