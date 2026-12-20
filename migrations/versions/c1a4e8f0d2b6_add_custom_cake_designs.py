"""Add custom cake designs.

Revision ID: c1a4e8f0d2b6
Revises: b2d6f8a1c3e5
Create Date: 2026-10-14 12:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "c1a4e8f0d2b6"
down_revision = "b2d6f8a1c3e5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "cake_designs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("size_key", sa.String(length=40), nullable=False),
        sa.Column("flavour_key", sa.String(length=40), nullable=False),
        sa.Column("frosting_key", sa.String(length=40), nullable=False),
        sa.Column("design_key", sa.String(length=40), nullable=False),
        sa.Column("eggless", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("message", sa.String(length=120), nullable=True),
        sa.Column("required_date", sa.Date(), nullable=True),
        sa.Column("unit_price", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column(
            "currency", sa.String(length=8), nullable=False, server_default="INR"
        ),
        sa.Column("summary_text", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="DRAFT"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_cake_design_user", "cake_designs", ["user_id"])

    with op.batch_alter_table("cart", schema=None) as batch_op:
        batch_op.add_column(sa.Column("custom_design_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_cart_custom_design_id_cake_designs",
            "cake_designs",
            ["custom_design_id"],
            ["id"],
        )
        batch_op.create_index(
            "idx_cart_custom_design", ["custom_design_id"], unique=False
        )

    with op.batch_alter_table("order_items", schema=None) as batch_op:
        batch_op.add_column(sa.Column("custom_design_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("design_summary", sa.Text(), nullable=True))
        batch_op.create_foreign_key(
            "fk_order_items_custom_design_id_cake_designs",
            "cake_designs",
            ["custom_design_id"],
            ["id"],
        )


def downgrade():
    with op.batch_alter_table("order_items", schema=None) as batch_op:
        batch_op.drop_constraint(
            "fk_order_items_custom_design_id_cake_designs", type_="foreignkey"
        )
        batch_op.drop_column("design_summary")
        batch_op.drop_column("custom_design_id")

    with op.batch_alter_table("cart", schema=None) as batch_op:
        batch_op.drop_index("idx_cart_custom_design")
        batch_op.drop_constraint(
            "fk_cart_custom_design_id_cake_designs", type_="foreignkey"
        )
        batch_op.drop_column("custom_design_id")

    op.drop_index("idx_cake_design_user", table_name="cake_designs")
    op.drop_table("cake_designs")
