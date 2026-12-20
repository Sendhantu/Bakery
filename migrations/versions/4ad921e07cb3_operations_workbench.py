"""Add operations, catalogue, inquiry and feedback fields."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMBLOB

revision = "4ad921e07cb3"
down_revision = "9bc07ed68154"


def upgrade():
    op.add_column("delivery_time_slots", sa.Column("max_workload", sa.Integer()))
    op.add_column("products", sa.Column("production_effort", sa.Integer()))
    op.add_column("products", sa.Column("publish_on", sa.Date()))
    op.add_column("products", sa.Column("retire_on", sa.Date()))
    op.add_column("products", sa.Column("seasonal_price", sa.Numeric(10, 2)))
    op.add_column("products", sa.Column("seasonal_from", sa.Date()))
    op.add_column("products", sa.Column("seasonal_until", sa.Date()))
    op.add_column("order_items", sa.Column("description_matched", sa.Boolean()))
    op.add_column("corporate_inquiries", sa.Column("reference_photo", sa.LargeBinary().with_variant(MEDIUMBLOB(), "mysql")))
    op.add_column("corporate_inquiries", sa.Column("is_custom_cake", sa.Boolean()))
    op.add_column("orders", sa.Column("packing_checks", sa.JSON()))
    op.add_column("products", sa.Column("pickup_holding_instructions", sa.Text()))


def downgrade():
    op.drop_column("corporate_inquiries", "is_custom_cake")
    op.drop_column("corporate_inquiries", "reference_photo")
    op.drop_column("order_items", "description_matched")
    for name in ("publish_on", "retire_on", "seasonal_price", "seasonal_from", "seasonal_until"):
        op.drop_column("products", name)
    op.drop_column("delivery_time_slots", "max_workload")
    op.drop_column("products", "production_effort")
    op.drop_column("products", "pickup_holding_instructions")
    op.drop_column("orders", "packing_checks")
