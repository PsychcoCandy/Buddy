"""Add unguessable tracking_token column and unique constraint to orders.

Revision ID: 0002_order_tracking_token
Revises: 0001_baseline
Create Date: 2026-12-30 22:45:00
"""

import secrets

from alembic import op
import sqlalchemy as sa


revision = "0002_order_tracking_token"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("orders") as batch_op:
        batch_op.add_column(
            sa.Column("tracking_token", sa.String(length=64), nullable=True)
        )

    connection = op.get_bind()
    order_ids = connection.execute(
        sa.text("SELECT id FROM orders WHERE tracking_token IS NULL ORDER BY id")
    ).scalars().all()
    for order_id in order_ids:
        connection.execute(
            sa.text("UPDATE orders SET tracking_token = :token WHERE id = :order_id"),
            {"token": secrets.token_urlsafe(32), "order_id": order_id},
        )

    with op.batch_alter_table("orders") as batch_op:
        batch_op.alter_column(
            "tracking_token",
            existing_type=sa.String(length=64),
            nullable=False,
        )
        batch_op.create_unique_constraint(
            "uq_orders_tracking_token",
            ["tracking_token"],
        )


def downgrade():
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_constraint("uq_orders_tracking_token", type_="unique")
        batch_op.drop_column("tracking_token")
