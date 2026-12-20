"""Store bakery serving estimates and per-size notification requests."""
from alembic import op
import sqlalchemy as sa

revision = "72cc905ba104"
down_revision = ("c1a4e8f0d2b6", "b1d2e3f4a5c6")
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("product_variants", sa.Column("servings_min", sa.Integer()))
    op.add_column("product_variants", sa.Column("servings_max", sa.Integer()))
    op.create_table("restock_requests",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("variant_id", sa.Integer(), sa.ForeignKey("product_variants.id", ondelete="CASCADE"), primary_key=True))


def downgrade():
    op.drop_table("restock_requests")
    with op.batch_alter_table("product_variants") as batch:
        batch.drop_column("servings_max")
        batch.drop_column("servings_min")
