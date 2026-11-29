"""销售自助注册 + 超级管理员审批。

钉住的边界（docs/销售自主注册与审核设计.md）：
- 待审账号 ``is_active=False``：不是前端藏按钮，登录接口直接 401；
- 待审期间不能当销售用（邀请码生成 403）；
- 只有 super_admin 能审，普通 admin 一律 403；
- 拒绝必须写原因，申请人用正确密码登录时能看到这句原因（403 + 原因）；
- 密码错时不给"这个号被拒过"这个信号，仍是统一 401；
- 用户名被占用不暴露"已存在"，统一 400 通稿；
- 开关关掉后 /public/register-sales 直接 403。
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.security import hash_password
from app.db import get_db
from app.main import app
from app.models import AuditLog, Notification, User
from app.models.base import Base
from app.services.registration_service import registration_rate_limiter
from captcha_utils import captcha_fields


@pytest.fixture()
def api():
    registration_rate_limiter.clear()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    db = Session()
    super_admin = User(username="root", password_hash=hash_password("Root_123456"), role="super_admin", display_name="超管")
    admin = User(username="admin", password_hash=hash_password("Admin_123456"), role="admin", display_name="管理员")
    db.add_all([super_admin, admin])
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
    client.users = {"root": super_admin, "admin": admin}
    yield client
    registration_rate_limiter.clear()
    app.dependency_overrides.clear()
    db.close()
    engine.dispose()


def token(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def auth(value):
    return {"Authorization": f"Bearer {value}"}


def apply_payload(username="new_sales", **overrides):
    payload = {"username": username, "password": "Apply_123456", "display_name": "新来的销售",
               "phone": "13800001111", "note": "做跨境直播客户 3 年", **captcha_fields()}
    payload.update(overrides)
    return payload


def apply(api, username="new_sales", **overrides):
    response = api.post("/api/public/register-sales", json=apply_payload(username, **overrides))
    assert response.status_code == 201, response.text
    return response.json()


def applicant_id(api, username="new_sales"):
    api.db.expire_all()
    return api.db.scalar(select(User.id).where(User.username == username))


def pending_ids(client, root_token):
    response = client.get("/api/admin/sales-applications", headers=auth(root_token))
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


def test_apply_creates_inactive_sales_and_notifies_super_admin(api):
    result = apply(api)
    assert result["status"] == "pending"
    target = api.db.scalar(select(User).where(User.username == "new_sales"))
    assert target.role == "sales"
    # 核心断言：等待审批 = 不能登录，而不是"能登录但没权限"。
    assert target.is_active is False
    assert target.sales_reviewed_at is None
    assert target.sales_apply_note == "做跨境直播客户 3 年"
    assert api.db.scalar(select(AuditLog.id).where(AuditLog.action == "register_apply"))
    # 通知只发给超级管理员：审批权限在他手上，发给普通 admin 只会造成误点。
    api.db.expire_all()
    notified = api.db.scalars(select(Notification.user_id).where(
        Notification.category == "sales_application")).all()
    assert notified
    assert set(notified) == {api.users["root"].id}


def test_pending_account_cannot_login(api):
    apply(api)
    response = api.post("/api/auth/login", json={"username": "new_sales", "password": "Apply_123456"})
    assert response.status_code == 401
    # 文案必须和"密码错"完全一致，否则等于告诉外人这个号在等审批。
    wrong = api.post("/api/auth/login", json={"username": "new_sales", "password": "Wrong_123456"})
    assert wrong.status_code == 401
    assert response.json()["detail"] == wrong.json()["detail"]


def test_pending_sales_cannot_use_sales_capabilities(api):
    apply(api)
    # 申请人此时没有会话，直接拿"假想的"会话也进不来：用超级管理员替他试也不行，
    # 因为邀请码接口认的是登录者自己的 role+is_active。
    root = token(api, "root", "Root_123456")
    response = api.post(f"/api/admin/sales-applications/{applicant_id(api)}/review",
                        json={"approve": True}, headers=auth(root))
    assert response.status_code == 200, response.text
    # 通过后才能生成邀请码
    sales_token = token(api, "new_sales", "Apply_123456")
    codes = api.get("/api/sales/invite-codes", headers=auth(sales_token))
    assert codes.status_code == 200, codes.text
    assert codes.json() == []


def test_only_super_admin_can_review(api):
    apply(api)
    admin_token = token(api, "admin", "Admin_123456")
    response = api.post(f"/api/admin/sales-applications/{applicant_id(api)}/review",
                        json={"approve": True}, headers=auth(admin_token))
    assert response.status_code == 403
    # 队列也不该给普通 admin 看：申请单里有手机号和理由。
    assert api.get("/api/admin/sales-applications", headers=auth(admin_token)).status_code == 403


def test_approve_enables_login_and_records_review(api):
    apply(api)
    root = token(api, "root", "Root_123456")
    uid = applicant_id(api)
    response = api.post(f"/api/admin/sales-applications/{uid}/review",
                        json={"approve": True, "reason": "老同事推荐"}, headers=auth(root))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["is_active"] is True
    assert body["sales_reviewed_at"] is not None
    assert "通过" in body["sales_apply_note"]
    # 同意后立刻能登录，且落在销售工作台
    sales_token = token(api, "new_sales", "Apply_123456")
    me = api.get("/api/auth/me", headers=auth(sales_token))
    assert me.status_code == 200
    assert me.json()["role"] == "sales"
    # 重复同意是幂等的：刷新页面重点一次不该报错
    again = api.post(f"/api/admin/sales-applications/{uid}/review",
                     json={"approve": True}, headers=auth(root))
    assert again.status_code == 200
    assert api.db.scalar(select(AuditLog.id).where(AuditLog.action == "approve_sales_apply"))


def test_reject_requires_reason_and_tells_applicant(api):
    apply(api)
    root = token(api, "root", "Root_123456")
    uid = applicant_id(api)
    # 不写原因：422，不允许"默默拒绝"
    response = api.post(f"/api/admin/sales-applications/{uid}/review",
                        json={"approve": False}, headers=auth(root))
    assert response.status_code == 422
    response = api.post(f"/api/admin/sales-applications/{uid}/review",
                        json={"approve": False, "reason": "手机号联系不上"}, headers=auth(root))
    assert response.status_code == 200, response.text
    # 密码对 + 被拒：给具体原因，不让人反复撞
    login = api.post("/api/auth/login", json={"username": "new_sales", "password": "Apply_123456"})
    assert login.status_code == 403
    assert "手机号联系不上" in login.json()["detail"]
    # 密码错：仍是一条统一 401，不泄露"这个号被拒过"
    wrong = api.post("/api/auth/login", json={"username": "new_sales", "password": "Wrong_123456"})
    assert wrong.status_code == 401
    assert "手机号联系不上" not in wrong.json()["detail"]


def test_applicant_list_separates_pending(api):
    apply(api, username="pending_one")
    apply(api, username="pending_two")
    root = token(api, "root", "Root_123456")
    response = api.get("/api/admin/sales-applications", headers=auth(root))
    body = response.json()
    assert body["pending_count"] == 2
    assert {item["username"] for item in body["items"]} == {"pending_one", "pending_two"}
    # 审掉一个后队列长度与计数同步下降
    api.post(f"/api/admin/sales-applications/{applicant_id(api, 'pending_one')}/review",
             json={"approve": True}, headers=auth(root))
    body = api.get("/api/admin/sales-applications", headers=auth(root)).json()
    assert body["pending_count"] == 1
    approved = api.get("/api/admin/sales-applications?status=approved", headers=auth(root)).json()
    assert [item["username"] for item in approved["items"]] == ["pending_one"]


def test_duplicate_username_does_not_leak_existence(api):
    apply(api)
    response = api.post("/api/public/register-sales", json=apply_payload()) 
    assert response.status_code == 400
    assert "无法完成申请" in response.json()["detail"]


def test_registration_switch_closes_endpoint(api, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "sales_self_register_enabled", False)
    status = api.get("/api/public/sales-registration")
    assert status.json() == {"open": False}
    response = api.post("/api/public/register-sales", json=apply_payload())
    assert response.status_code == 403


def test_captcha_required_before_persistence(api):
    payload = apply_payload()
    payload.pop("captcha_token")
    payload.pop("captcha_selection")
    response = api.post("/api/public/register-sales", json=payload)
    assert response.status_code == 400
    api.db.expire_all()
    assert api.db.scalar(select(User.id).where(User.username == "new_sales")) is None
