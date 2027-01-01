"""Add source column and check constraint to orders.

Revision ID: 0003_order_source
Revises: 0002_order_tracking_token
Create Date: 2027-01-01 12:30:00
"""

from alembic import op
import sqlalchemy as sa


revision = "0003_order_source"
down_revision = "0002_order_tracking_token"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(
            sa.Column("source", sa.String(length=20), nullable=True)
        )

    connection = op.get_bind()
    connection.execute(
        sa.text("UPDATE orders SET source = 'online' WHERE source IS NULL")
    )

    with op.batch_alter_table("orders") as batch_op:
        batch_op.alter_column(
            "source",
            existing_type=sa.String(length=20),
            nullable=False,
            server_default="online",
        )
        batch_op.create_check_constraint(
            "ck_orders_source",
            "source IN ('online', 'phone')",
        )


def downgrade():
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("ck_orders_source", type_="check")
        batch_op.drop_column("source")
