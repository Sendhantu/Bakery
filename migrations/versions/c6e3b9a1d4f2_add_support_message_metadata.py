"""Add structured metadata for support messages.

Revision ID: c6e3b9a1d4f2
Revises: b2d6f8a1c3e5
Create Date: 2026-08-20
"""

from alembic import op
import sqlalchemy as sa


revision = "c6e3b9a1d4f2"
down_revision = "b2d6f8a1c3e5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "messages",
        sa.Column("message_type", sa.String(40), nullable=False, server_default="text"),
    )
    op.add_column("messages", sa.Column("metadata_json", sa.Text()))


def downgrade():
    op.drop_column("messages", "metadata_json")
    op.drop_column("messages", "message_type")
