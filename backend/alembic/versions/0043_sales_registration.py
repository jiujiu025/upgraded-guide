"""销售自助注册审核：users 加两列。

- ``sales_apply_note``：申请时填的理由（最多 500 字），管理员拒绝时把原因写回同一列，
  申请人下次登录能看到"为什么被拒"，而不是一句"账号停用"。
- ``sales_reviewed_at``：审批时间。非空即"已审过"，未审的销售账号这个字段为 NULL。

不加 status 枚举列：``is_active`` + ``role`` 已经能表达三态（待审 / 通过 / 拒绝），
再开一列只会多一份可能和它们不一致的事实来源。
"""
from alembic import op
import sqlalchemy as sa

revision = "0043_sales_registration"
down_revision = "0042_ip_pool"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("sales_apply_note", sa.String(length=500), nullable=True))
    op.add_column("users", sa.Column("sales_reviewed_at", sa.DateTime(), nullable=True))
    # 后台"销售管理"默认按待审过滤，走 (role, is_active) 组合筛选，补一条复合索引
    # 让"只看待审"不必全表扫 users（销售数上百后这个差别会明显）。
    op.create_index("ix_users_role_is_active", "users", ["role", "is_active"])


def downgrade() -> None:
    op.drop_index("ix_users_role_is_active", table_name="users")
    op.drop_column("users", "sales_reviewed_at")
    op.drop_column("users", "sales_apply_note")
