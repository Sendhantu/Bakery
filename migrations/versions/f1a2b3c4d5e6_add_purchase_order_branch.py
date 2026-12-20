"""Add branch ownership to purchase orders.

Revision ID: f1a2b3c4d5e6
Revises: e6f7a8b9c0d1
Create Date: 2026-10-06
"""

from alembic import op
import sqlalchemy as sa


revision = "f1a2b3c4d5e6"
down_revision = "e6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("purchase_orders", schema=None) as batch_op:
        batch_op.add_column(sa.Column("branch_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_purchase_orders_branch_id_branches",
            "branches",
            ["branch_id"],
            ["id"],
        )
        batch_op.create_index("idx_purchase_order_branch", ["branch_id"])


def downgrade():
    with op.batch_alter_table("purchase_orders", schema=None) as batch_op:
        batch_op.drop_index("idx_purchase_order_branch")
        batch_op.drop_constraint(
            "fk_purchase_orders_branch_id_branches",
            type_="foreignkey",
        )
        batch_op.drop_column("branch_id")
