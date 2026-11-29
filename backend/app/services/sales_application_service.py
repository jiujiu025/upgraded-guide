"""销售自助注册 + 超级管理员审批。

链路：申请人填表（用户名/姓名/手机/密码/理由）→ 后端建一个 ``role=sales`` +
``is_active=False`` 的账号 → 通知超级管理员 → 管理员在「销售管理」点同意或拒绝。

三条硬规则（对应 docs/销售自主注册与审核设计.md）：

1. **待审账号登不进去。** 不是前端藏按钮：``/auth/login`` 对 ``is_active=False``
   直接 401，和"已停用"同一句文案，不给攻击者探测"这个账号存在但没批"的信号。
2. **待审账号不算销售。** 邀请码生成、客户归属、业绩统计全部以 ``is_active``
   为准，未审的号拿不到任何业务能力——这也是敢开放自助注册的前提。
3. **拒绝要讲原因。** 原因写回 ``sales_apply_note``，申请人填对密码登录时会被
   单独告知"你的申请未通过：xxx"，而不是一句"账号或密码无效"让人反复撞。
"""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Notification, User
from app.models.base import utcnow


def registration_open() -> bool:
    return get_settings().sales_self_register_enabled


def ensure_registration_open() -> None:
    if not registration_open():
        raise HTTPException(status_code=403, detail="销售自助注册暂未开放，请联系管理员开通账号")


def _notify_super_admins(db: Session, title: str, content: str, marker: str) -> int:
    """只发超级管理员，不走 notify_admins。

    通用 ``notify_admins`` 是给"定时任务出了状况"那种需要所有管理员知道的事用的，
    默认收件人是 (admin, super_admin)。审批通知发给没有审批权的人，等于制造
    "点进去发现没权限"的无效打扰，所以这里单独收窄到 super_admin。
    """
    recipients = list(db.scalars(select(User.id).where(
        User.role == "super_admin", User.is_active.is_(True))).all())
    for admin_id in recipients:
        db.add(Notification(user_id=admin_id, title=title, content=content,
                            category="sales_application"))
    return len(recipients)


def create_pending_sales(db: Session, *, username: str, password_hash: str,
                         display_name: str, phone: str, note: str | None) -> User:
    """建待审销售账号。用户名重名不暴露"已存在"——统一报"无法完成申请"。"""
    if db.scalar(select(User.id).where(User.username == username)) is not None:
        raise ValueError("duplicate_username")
    applicant = User(
        username=username,
        password_hash=password_hash,
        role="sales",
        display_name=display_name,
        phone=phone,
        is_active=False,
        must_change_password=False,
        sales_apply_note=note,
    )
    db.add(applicant)
    db.flush()
    return applicant


def notify_application(db: Session, applicant: User) -> None:
    _notify_super_admins(
        db,
        "新的销售注册申请",
        f"{applicant.display_name}（{applicant.username}，{applicant.phone or '未填手机'}）"
        f"申请成为销售。理由：{applicant.sales_apply_note or '未填写'}。"
        "请到「销售管理 → 待审」同意或拒绝。",
        marker=f"sales_apply:{applicant.id}",
    )


def _load_pending(db: Session, user_id: int) -> User:
    target = db.get(User, user_id)
    if target is None or target.role != "sales":
        raise HTTPException(status_code=404, detail="申请不存在")
    return target


def approve(db: Session, actor: User, user_id: int, *, reason: str | None = None,
            display_name: str | None = None) -> User:
    target = _load_pending(db, user_id)
    if target.is_active:
        # 同意两次是个正常的误操作（刷新页面重点一次），不该报错吓人。
        return target
    target.is_active = True
    target.sales_reviewed_at = utcnow()
    if display_name:
        target.display_name = display_name
    # 审批备注栏改成审批记录，避免"申请理由"和"审批人"混在一格里看不懂。
    target.sales_apply_note = f"[通过 {actor.display_name or actor.username}] {(reason or '').strip() or '无补充'}".strip()
    db.flush()
    return target


def reject(db: Session, actor: User, user_id: int, reason: str) -> User:
    target = _load_pending(db, user_id)
    if not (reason or "").strip():
        raise HTTPException(status_code=422, detail="拒绝必须填写原因，申请人会看到这句话")
    if target.is_active:
        raise HTTPException(status_code=409, detail="该账号已启用，请先停用再拒绝")
    target.is_active = False
    target.sales_reviewed_at = utcnow()
    target.sales_apply_note = f"[拒绝 {actor.display_name or actor.username}] {reason.strip()}"
    db.flush()
    return target


def rejection_reason_for(db: Session, user: User) -> str | None:
    """登录失败时用来区分"从未提交过"和"提交了但被拒"。

    只在密码已经校验通过后才调用——否则等于把"这个账号被拒过"免费给出去。
    """
    if user.role != "sales" or user.is_active or user.sales_reviewed_at is None:
        return None
    note = user.sales_apply_note or ""
    return note.split("]", 1)[-1].strip() if note.startswith("[拒绝") else None
