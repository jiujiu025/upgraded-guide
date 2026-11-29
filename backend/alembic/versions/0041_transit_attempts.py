"""transit_provisions 增加重试计数与失败步骤。

定时任务要靠 ``attempt_count`` / ``last_attempt_at`` 做退避：一张配不好的单
不能被每 15 分钟重启一次 Xray（同机客户瞬断），所以要"越失败越慢"。
``last_error_step`` 存人看的步骤名（建入站/加出站/存模板/重启…），
让「待配中转」页面不用去翻系统日志就能知道卡在哪一步。
"""
from alembic import op
import sqlalchemy as sa

revision = "0041_transit_attempts"
down_revision = "0040_transit_route_pin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("transit_provisions") as batch:
        batch.add_column(sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("last_attempt_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("last_error_step", sa.String(length=40), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("transit_provisions") as batch:
        batch.drop_column("last_error_step")
        batch.drop_column("last_attempt_at")
        batch.drop_column("attempt_count")
