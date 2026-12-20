"""Add store latitude/longitude to delivery zone settings.

Revision ID: a1b2c3d4e5f6
Revises: d4e5f6a7b8c9
Create Date: 2026-10-08
"""

from alembic import op
import sqlalchemy as sa

revision = "a1b2c3d4e5f6"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "delivery_zone_settings",
        sa.Column("store_latitude", sa.Float(), nullable=True),
    )
    op.add_column(
        "delivery_zone_settings",
        sa.Column("store_longitude", sa.Float(), nullable=True),
    )


def downgrade():
    op.drop_column("delivery_zone_settings", "store_longitude")
    op.drop_column("delivery_zone_settings", "store_latitude")