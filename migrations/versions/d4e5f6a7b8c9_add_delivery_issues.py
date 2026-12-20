"""add delivery issues and merge migration heads

Revision ID: d4e5f6a7b8c9
Revises: b2d6f8a1c3e5, c3d4e5f6a7b8
Create Date: 2026-10-08 09:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c9"
down_revision = ("b2d6f8a1c3e5", "c3d4e5f6a7b8")
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "delivery_issues",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=True),
        sa.Column("agent_id", sa.Integer(), nullable=True),
        sa.Column("issue_type", sa.String(length=40), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("resolution", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("reported_by_id", sa.Integer(), nullable=True),
        sa.Column("resolved_by_id", sa.Integer(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["agent_id"], ["delivery_agents.id"]),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"]),
        sa.ForeignKeyConstraint(["reported_by_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["resolved_by_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_delivery_issue_branch_status",
        "delivery_issues",
        ["branch_id", "status"],
    )
    op.create_index("idx_delivery_issue_order", "delivery_issues", ["order_id"])


def downgrade():
    op.drop_index("idx_delivery_issue_order", table_name="delivery_issues")
    op.drop_index("idx_delivery_issue_branch_status", table_name="delivery_issues")
    op.drop_table("delivery_issues")
