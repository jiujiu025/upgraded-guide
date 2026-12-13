"""订单履约、上游续费定位与未交付退款。"""
from alembic import op
import sqlalchemy as sa

revision = "0047_order_fulfilment"
down_revision = "0046_backup_format"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("refunded_quantity", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("replacement_confirmed_at", sa.DateTime()))
        batch.add_column(sa.Column("renewal_asset_id", sa.Integer()))
        batch.add_column(sa.Column("renewal_attempted_at", sa.DateTime()))
    with op.batch_alter_table("ip_assets") as batch:
        batch.add_column(sa.Column("supplier_account_id", sa.String(80)))
        batch.add_column(sa.Column("last_line_id", sa.Integer()))
    op.create_table(
        "undelivered_refunds",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("payment_order_id", sa.Integer(), sa.ForeignKey("payment_orders.id"), nullable=False),
        sa.Column("amount_cents", sa.BigInteger(), nullable=False),
        sa.Column("channel", sa.String(30), nullable=False),
        sa.Column("external_reference", sa.String(120)),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.UniqueConstraint("payment_order_id"),
    )
    for column in ("payment_order_id", "actor_user_id"):
        op.create_index(f"ix_undelivered_refunds_{column}", "undelivered_refunds", [column])


def downgrade():
    raise RuntimeError("履约与退款凭证不可删除；回滚代码时保留扩展表和列")
