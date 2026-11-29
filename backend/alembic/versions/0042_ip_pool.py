"""IP 资源池：ip_assets（台账）+ ip_forwards（转发到中转面板）。

为什么新建两张表而不是复用 procurements：
- ``procurements`` 是"一次采购凭据"，唯一键是 (order_id, line_index)，且不存密码；
  资源池要回答"这个 IP 现在谁在用、转过给哪台面板"，生命周期比一次采购长；
- 手动录入的 IP 根本没有采购记录。

唯一约束选 (ip, port)：同一个 IP 上的不同端口算不同可售资源，
重复入库靠它挡住（重复采购不会把台账写重）。
"""
from alembic import op
import sqlalchemy as sa

revision = "0042_ip_pool"
down_revision = "0041_transit_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ip_assets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ip", sa.String(length=64), nullable=False),
        sa.Column("port", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("encrypted_credentials", sa.Text(), nullable=True),
        sa.Column("source", sa.String(length=20), nullable=False, server_default="supplier"),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("suppliers.id"), nullable=True),
        sa.Column("source_ref", sa.String(length=80), nullable=True),
        sa.Column("procurement_id", sa.Integer(), sa.ForeignKey("procurements.id"), nullable=True),
        sa.Column("region_id", sa.Integer(), sa.ForeignKey("regions.id"), nullable=True),
        sa.Column("country_code", sa.String(length=10), nullable=True),
        sa.Column("country_name", sa.String(length=120), nullable=True),
        sa.Column("city_name", sa.String(length=160), nullable=True),
        sa.Column("segment", sa.String(length=64), nullable=True),
        sa.Column("ip_type", sa.String(length=30), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="idle"),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id"), nullable=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id"), nullable=True),
        sa.Column("line_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("note", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("ip", "port", name="uq_ip_asset_ip_port"),
    )
    for name, column in (
        ("ix_ip_assets_ip", "ip"),
        ("ix_ip_assets_source", "source"),
        ("ix_ip_assets_supplier_id", "supplier_id"),
        ("ix_ip_assets_source_ref", "source_ref"),
        ("ix_ip_assets_procurement_id", "procurement_id"),
        ("ix_ip_assets_region_id", "region_id"),
        ("ix_ip_assets_country_code", "country_code"),
        ("ix_ip_assets_city_name", "city_name"),
        ("ix_ip_assets_segment", "segment"),
        ("ix_ip_assets_ip_type", "ip_type"),
        ("ix_ip_assets_status", "status"),
        ("ix_ip_assets_customer_id", "customer_id"),
        ("ix_ip_assets_order_id", "order_id"),
        ("ix_ip_assets_line_id", "line_id"),
    ):
        op.create_index(name, "ip_assets", [column])

    op.create_table(
        "ip_forwards",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("ip_assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("transit_vps_id", sa.Integer(), sa.ForeignKey("transit_vps.id"), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="pending"),
        sa.Column("inbound_id", sa.Integer(), nullable=True),
        sa.Column("inbound_port", sa.Integer(), nullable=True),
        sa.Column("outbound_tag", sa.String(length=80), nullable=True),
        sa.Column("node_link", sa.Text(), nullable=True),
        sa.Column("remark", sa.String(length=160), nullable=True),
        sa.Column("exit_ip", sa.String(length=64), nullable=True),
        sa.Column("error_code", sa.String(length=60), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("last_error_step", sa.String(length=40), nullable=True),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    for name, column in (
        ("ix_ip_forwards_asset_id", "asset_id"),
        ("ix_ip_forwards_transit_vps_id", "transit_vps_id"),
        ("ix_ip_forwards_status", "status"),
    ):
        op.create_index(name, "ip_forwards", [column])


def downgrade() -> None:
    op.drop_table("ip_forwards")
    op.drop_table("ip_assets")
