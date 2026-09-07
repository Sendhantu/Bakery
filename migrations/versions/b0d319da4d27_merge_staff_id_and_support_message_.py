"""merge staff id and support message migrations

Revision ID: b0d319da4d27
Revises: c4e7a1b9d2f6, c6e3b9a1d4f2
Create Date: 2026-08-21 10:13:16.790407

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'b0d319da4d27'
down_revision = ('c4e7a1b9d2f6', 'c6e3b9a1d4f2')
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
