"""备份格式区分：transit_backups 加 format / db_kind / panel_version。

背景（2026-12-01）：之前只有一种备份——平台调 API 逐条读入站与 Xray 模板，
恢复时逐条 add_inbound。而运营实际一直手动用的是面板自带的
「系统状态 → 管理 → 备份与恢复」，产出的是整库快照（x-ui.db / x-ui.dump），
恢复是整库覆盖。两者语义完全不同，混在一个列表里迟早出事：

- 拿 V2 包去面板恢复页上传 → 面板不认这个格式，用户会以为备份坏了；
- 拿 V1 包走 V2 恢复 → 读出 JSON 失败，报错信息对用户毫无意义；
- 最危险的是**不知道自己在整库覆盖**：V1 恢复会把目标面板的登录账号
  一起换成备份里的那份，操作人可能直接登不上面板。

所以加一列 format 显式区分，恢复接口也按 format 拒绝错配的包。

取值：
- ``v1`` 面板原生整库快照（sqlite .db / postgres .dump）
- ``v2`` 平台结构化快照（入站 + Xray 出站路由的 JSON）

老数据一律视为 v2（之前只有这一种），所以 server_default 设为 'v2'，
不需要回填脚本。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "0046_backup_format"
down_revision = "0045_ip_asset_note_color"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("transit_backups")}
    with op.batch_alter_table("transit_backups") as batch:
        if "format" not in columns:
            # server_default 让存量行直接变成 'v2'，避免一次全表 UPDATE
            batch.add_column(sa.Column("format", sa.String(length=8), nullable=False,
                                       server_default="v2"))
            batch.create_index("ix_transit_backups_format", ["format"])
            batch.create_check_constraint(
                "ck_transit_backups_format",
                "format IN ('v1', 'v2')",
            )
        if "db_kind" not in columns:
            batch.add_column(sa.Column("db_kind", sa.String(length=16), nullable=True))
        if "panel_version" not in columns:
            batch.add_column(sa.Column("panel_version", sa.String(length=32), nullable=True))


def downgrade() -> None:
    inspector = inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("transit_backups")}
    with op.batch_alter_table("transit_backups") as batch:
        for name in ("panel_version", "db_kind", "format"):
            if name in columns:
                batch.drop_column(name)
