"""线路备注标签色：customer_lines 加一列 note_color。

客户名下的线路通常是同一产品开多条（美国 5 条、英国 3 条），只靠备注文字
在列表里仍要靠读。给备注配一个颜色就能"按色分组"扫读。

存字符串而不是枚举：
- 颜色是纯展示属性，取值由后端 ``NOTE_COLORS`` 白名单把关（见 routes.py），
  数据库层再卡一层 CHECK，避免脏值进库导致前端渲染成透明标签；
- 不做整数色号，避免"3 号色"这种要靠文档才能读懂的存储值。

不改表结构里的其他字段：``customer_note`` 继续存文字，颜色与它一一对应，
NULL 表示未设色（前端按无色彩标签渲染）。

SQLite 不支持 ALTER 加约束，必须走 batch 模式（项目里 0002/0004 等都是这个写法）；
加列前先查是否存在，重复执行不会炸。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0044_line_note_color"
down_revision = "0043_sales_registration"
branch_labels = None
depends_on = None

ALLOWED = ("blue", "amber", "green", "purple")


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("customer_lines")}
    if "note_color" in columns:
        return
    with op.batch_alter_table("customer_lines") as batch:
        batch.add_column(sa.Column("note_color", sa.String(length=16), nullable=True))
        # 只允许四个取值 + NULL。用 CHECK 而不是 ENUM：以后加颜色只改一处白名单，
        # 不用跑 ALTER TYPE（PostgreSQL 改 ENUM 的代价比 MySQL 大得多）。
        batch.create_check_constraint(
            "ck_customer_lines_note_color",
            "note_color IS NULL OR note_color IN ('blue', 'amber', 'green', 'purple')",
        )


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("customer_lines")}
    if "note_color" not in columns:
        return
    with op.batch_alter_table("customer_lines") as batch:
        batch.drop_column("note_color")
