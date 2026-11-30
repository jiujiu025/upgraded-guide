"""IP 台账标签色：ip_assets 加 note_color。

和客户线路（0044）用同一套取值，让人在一个系统里只需要记四个颜色：
蓝 / 黄 / 绿 / 紫。运营用它按用途分组，比如"直播专用""待测""肖总号段"。

为什么加索引：筛选条点一下就是 ``WHERE note_color = ?``，台账到几千条时
全表扫会明显慢；这类低基数列的 B-tree 索引很小，代价可以忽略。

downgrade 注意：SQLite 不支持 ALTER 约束，CHECK 会随 batch 重建的列一起消失，
单独 drop_constraint 会报 "No support for ALTER of constraints"，所以只删列。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0045_ip_asset_note_color"
# 两个 0045 都是 0044 的子节点时 Alembic 会报 "Multiple heads"，
# 部署时 `alembic upgrade head` 直接失败（退出码非 0，不是警告）。
# 这里接在同一批工作的 0045_line_suspend 之后，串成单链。
down_revision = "0045_line_suspend"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("ip_assets")}
    if "note_color" in columns:
        return
    with op.batch_alter_table("ip_assets") as batch:
        batch.add_column(sa.Column("note_color", sa.String(length=16), nullable=True))
        batch.create_index("ix_ip_assets_note_color", ["note_color"])
        # 与 customer_lines 同一条白名单约束：脏值不该等到渲染层才发现
        batch.create_check_constraint(
            "ck_ip_assets_note_color",
            "note_color IS NULL OR note_color IN ('blue', 'amber', 'green', 'purple')",
        )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("ip_assets")}
    if "note_color" not in columns:
        return
    with op.batch_alter_table("ip_assets") as batch:
        batch.drop_column("note_color")
