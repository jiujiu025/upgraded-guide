"""线路备注标签色：白名单、清空联动、不误清。

三条行为都要钉住，因为它们都是"静默失败"型的 bug：
- 脏色值必须被 422 挡住，而不是落库后渲染成透明标签；
- 清空备注时颜色要一起清，否则列表里会出现没有文字的彩条；
- 老客户端只提交文字时不覆盖已有颜色，否则一次改字就把颜色弄丢。

注意：BadRequest 的 body 里不能有非标准 json 字段之外的内容，所以这里只断言状态码。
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
from app.models import Customer, CustomerLine, Node, Product, Region, User
from app.models.base import Base, utcnow
from app.services.registration_service import registration_rate_limiter


@pytest.fixture()
def api():
    registration_rate_limiter.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    region = Region(name="香港", country_code="HK")
    db.add(region)
    db.flush()
    user = User(username="customer_a", password_hash=hash_password("Customer_123456"), role="customer", display_name="客户 A")
    db.add(user)
    db.flush()
    customer = Customer(name="客户 A", email="a@example.com", user_id=user.id)
    product = Product(name="香港产品", product_type="直播线路", price=100, billing_days=30, region_id=region.id)
    node = Node(name="香港节点", server="127.0.0.1", port=1, protocol="VLESS", region_id=region.id, health_status="healthy")
    db.add_all([customer, product, node])
    db.flush()
    db.add(CustomerLine(
        customer_id=customer.id, node_id=node.id, product_id=product.id,
        started_at=utcnow(), expires_at=utcnow() + timedelta(days=30),
    ))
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
    client.line_id = db.scalar(select(CustomerLine.id))
    yield client
    registration_rate_limiter.clear()
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def _headers(api):
    response = api.post("/api/auth/login", json={"username": "customer_a", "password": "Customer_123456"})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_note_color_is_saved_and_returned(api):
    headers = _headers(api)
    response = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "主账号专用", "note_color": "purple"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["note_color"] == "purple"
    assert response.json()["customer_note"] == "主账号专用"


def test_note_color_rejects_unknown_value(api):
    headers = _headers(api)
    response = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "随便写", "note_color": "red"},
        headers=headers,
    )
    assert response.status_code == 422


def test_clearing_note_clears_color(api):
    headers = _headers(api)
    api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "备用线路", "note_color": "blue"},
        headers=headers,
    )
    response = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": None, "note_color": "blue"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["customer_note"] is None
    assert response.json()["note_color"] is None


def test_text_only_update_keeps_existing_color(api):
    headers = _headers(api)
    api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "旧名字", "note_color": "green"},
        headers=headers,
    )
    response = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "新名字"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["customer_note"] == "新名字"
    assert response.json()["note_color"] == "green"


def test_sales_and_admin_read_note_color(api):
    """客户打的标签色必须在销售端与后台可见，但销售不能替客户改。

    销售端走 ``customer_line_payload``，后台客户详情走 ``customer_admin_routes``
    的线路明细，两处各自拼 dict，漏一处就会出现"客户看得到、销售看不到"。
    """
    from app.models import Customer, User
    from app.core.security import hash_password

    headers = _headers(api)
    response = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "主账号专用", "note_color": "amber"},
        headers=headers,
    )
    assert response.status_code == 200

    sales = User(username="sales_x", password_hash=hash_password("Sales_123456"), role="sales", display_name="销售 X")
    api.db.add(sales)
    api.db.flush()
    api.db.query(Customer).update({"sales_id": sales.id})
    api.db.commit()

    login = api.post("/api/auth/login", json={"username": "sales_x", "password": "Sales_123456"})
    assert login.status_code == 200, login.text
    sales_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    listed = api.get("/api/sales/lines", headers=sales_headers)
    assert listed.status_code == 200
    row = next(item for item in listed.json() if item["id"] == api.line_id)
    assert row["customer_note"] == "主账号专用"
    assert row["note_color"] == "amber"

    # 销售自己去改应该被拒（接口只开放给 customer 角色）
    denied = api.patch(
        f"/api/customer/lines/{api.line_id}/note",
        json={"customer_note": "销售偷改", "note_color": "blue"},
        headers=sales_headers,
    )
    assert denied.status_code in (401, 403)


def test_admin_customer_list_counts_purple_lines(api):
    """客户管理列表要能看到四种标签色各自的线路数，且只算未删除的。

    这个字段是 CASE 聚合算出来的，最容易出的错是把总线路数当成某个颜色数，
    或者把已删除线路也算进去，所以四种颜色 + 一条已删除线一起铺开验。
    """
    from app.core.security import hash_password
    from app.models import Customer, CustomerLine, Node, Product, User
    from app.models.base import utcnow

    admin = User(username="admin_x", password_hash=hash_password("Admin_123456"), role="admin", display_name="管理员")
    api.db.add(admin)
    api.db.flush()
    customer = api.db.query(Customer).first()
    node = api.db.query(Node).first()
    product = api.db.query(Product).first()
    base = api.db.query(CustomerLine).filter(CustomerLine.customer_id == customer.id).first()
    assert base is not None
    # 原有那条不设色；再铺蓝、绿、紫各一条，外加一条已删除的紫
    api.db.query(CustomerLine).filter(CustomerLine.id == base.id).update({"note_color": None})
    for color, status in (("blue", "active"), ("green", "active"), ("purple", "active"), ("purple", "deleted")):
        api.db.add(CustomerLine(
            customer_id=customer.id, node_id=node.id, product_id=product.id,
            started_at=utcnow(), expires_at=utcnow() + timedelta(days=30),
            status=status, note_color=color,
        ))
    api.db.commit()

    login = api.post("/api/auth/login", json={"username": "admin_x", "password": "Admin_123456"})
    assert login.status_code == 200, login.text
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = api.get("/api/admin/customers", headers=headers)
    assert response.status_code == 200, response.text
    row = next(item for item in response.json()["items"] if item["id"] == customer.id)
    # 已删除那条不算紫色；没打色的那条不进任何颜色
    assert row["note_color_counts"] == {"blue": 1, "amber": 0, "green": 1, "purple": 1}
    # 总线路数同样排除已删除：空色 1 + 蓝 1 + 绿 1 + 紫 1
    assert row["line_count"] == 4


def test_admin_line_records_filter_by_note_color(api):
    """详情页按颜色筛选：点"蓝色 N 条"要真的只剩蓝色线路。"""
    from app.core.security import hash_password
    from app.models import Customer, CustomerLine, Node, Product, User
    from app.models.base import utcnow

    admin = User(username="admin_y", password_hash=hash_password("Admin_123456"), role="admin", display_name="管理员")
    api.db.add(admin)
    api.db.flush()
    customer = api.db.query(Customer).first()
    node = api.db.query(Node).first()
    product = api.db.query(Product).first()
    for color in ("blue", "blue", "purple"):
        api.db.add(CustomerLine(
            customer_id=customer.id, node_id=node.id, product_id=product.id,
            started_at=utcnow(), expires_at=utcnow() + timedelta(days=30),
            status="active", note_color=color,
        ))
    api.db.commit()

    login = api.post("/api/auth/login", json={"username": "admin_y", "password": "Admin_123456"})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = api.get(
        f"/api/admin/customers/{customer.id}/records",
        params={"kind": "lines", "note_color": "blue"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 2
    assert {item["note_color"] for item in payload["items"]} == {"blue"}

    # 脏色值由 Query 的 pattern 挡在 422，不进 SQL
    bad = api.get(
        f"/api/admin/customers/{customer.id}/records",
        params={"kind": "lines", "note_color": "red"},
        headers=headers,
    )
    assert bad.status_code == 422


def test_customer_lines_pagination_is_backward_compatible(api):
    """传 page 返回分页对象，不传仍是裸数组。

    收件箱（InboxView）直接按数组解析 /customer/lines，改结构会把它打挂，
    所以这里用一个用例把两种形态都钉住。
    """
    headers = _headers(api)

    legacy = api.get("/api/customer/lines", headers=headers)
    assert legacy.status_code == 200
    assert isinstance(legacy.json(), list)

    paged = api.get("/api/customer/lines", params={"page": 1, "page_size": 10}, headers=headers)
    assert paged.status_code == 200
    body = paged.json()
    assert isinstance(body, dict)
    assert body["page"] == 1 and body["page_size"] == 10
    assert body["total"] >= 1
    assert "status_counts" in body and "color_counts" in body


def test_renewals_pagination_not_squashed_by_response_model(api):
    """分页接口不能带 response_model=list[...]。

    带上的话 FastAPI 会按数组校验返回值，分页对象要么被转成空数组要么直接 500，
    而且报错发生在响应阶段，调用方只看到"没有数据"——很难定位。
    这里同时验证"不传 page 仍是数组"的兼容形态。
    """
    headers = _headers(api)

    legacy = api.get("/api/customer/renewals", headers=headers)
    assert legacy.status_code == 200
    assert isinstance(legacy.json(), list)

    paged = api.get("/api/customer/renewals", params={"page": 1, "page_size": 10}, headers=headers)
    assert paged.status_code == 200, paged.text
    body = paged.json()
    assert isinstance(body, dict)
    assert body["page"] == 1 and body["page_size"] == 10
    assert "total" in body and "items" in body
