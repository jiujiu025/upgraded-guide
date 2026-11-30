"""线路停用：customer_lines 加 suspended_reason / suspended_at。

背景（2026-11-30）：``CustomerLine.status`` 原本同时表示"服务在不在跑"和"到期没到期"，
``disabled`` 只在前端文案和注释里存在，没有任何接口能把它写进库——等于凭空少了一个能力：
线路被停掉（欠费、违规、上游回收）时，运营只能删线路，客户想续费也找不到入口。

这次把它补实：
- ``status = "disabled"`` 由管理员接口写入，客户侧视为"不能用"，订阅里自然消失；
- 停用原因单独存列，客户能看到"为什么停"，而不是和客户自建备注混在一起；
- 续费收款后由 ``settle_renewal`` 自动恢复 ``active``（客户付了钱就继续用）。

三个列都不改 ``status`` 本身（它已是 String(30)，够用），也不回填历史数据：
存量库里 ``disabled`` 的行数为 0（删线路只有 ``deleted``，没有停用入口）。
"""
from alembic import op
import sqlalchemy as sa

revision = "0045_line_suspend"
down_revision = "0044_line_note_color"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("customer_lines", sa.Column("suspended_reason", sa.String(length=200), nullable=True))
    op.add_column("customer_lines", sa.Column("suspended_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("customer_lines", "suspended_at")
    op.drop_column("customer_lines", "suspended_reason")
