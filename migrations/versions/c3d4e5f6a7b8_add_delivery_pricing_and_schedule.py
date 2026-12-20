"""add delivery pricing and schedule tables

Revision ID: c3d4e5f6a7b8
Revises: f1a2b3c4d5e6
Create Date: 2026-10-07 09:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "c3d4e5f6a7b8"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "delivery_pricing_configs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("base_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("per_km_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("free_delivery_threshold", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("minimum_order_value", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("maximum_delivery_distance_km", sa.Numeric(8, 2), nullable=False, server_default="0"),
        sa.Column("express_delivery_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("peak_hour_fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("peak_hours_start", sa.String(length=5), nullable=True),
        sa.Column("peak_hours_end", sa.String(length=5), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("branch_id"),
    )

    op.create_table(
        "delivery_pricing_rules",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("min_distance_km", sa.Numeric(8, 2), nullable=False, server_default="0"),
        sa.Column("max_distance_km", sa.Numeric(8, 2), nullable=False, server_default="0"),
        sa.Column("fee", sa.Numeric(10, 2), nullable=False, server_default="0"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_delivery_pricing_rule_branch",
        "delivery_pricing_rules",
        ["branch_id", "min_distance_km", "max_distance_km"],
    )

    op.create_table(
        "delivery_time_slots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.Column("max_orders", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_delivery_time_slot_branch",
        "delivery_time_slots",
        ["branch_id", "sort_order"],
    )

    op.create_table(
        "delivery_day_availability",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("day_of_week", sa.Integer(), nullable=False),
        sa.Column("is_available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("branch_id", "day_of_week", name="uq_delivery_day_branch"),
    )

    op.create_table(
        "delivery_holidays",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=True),
        sa.Column("is_closed", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("branch_id", "date", name="uq_delivery_holiday_branch_date"),
    )


def downgrade():
    op.drop_table("delivery_holidays")
    op.drop_table("delivery_day_availability")
    op.drop_index("idx_delivery_time_slot_branch", table_name="delivery_time_slots")
    op.drop_table("delivery_time_slots")
    op.drop_index("idx_delivery_pricing_rule_branch", table_name="delivery_pricing_rules")
    op.drop_table("delivery_pricing_rules")
    op.drop_table("delivery_pricing_configs")