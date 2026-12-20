"""Add pickup staging, kitchen acknowledgements and item resolutions."""

from alembic import op
import sqlalchemy as sa

revision = "9bc07ed68154"
down_revision = "8ad400ce9631"


def columns():
    return {
        "orders": [
            sa.Column("pickup_shelf", sa.String(80)),
            sa.Column("pickup_package_count", sa.Integer()),
            sa.Column("pickup_collected_at", sa.DateTime()),
        ],
        "refunds": [
            sa.Column("order_item_id", sa.Integer()),
            sa.Column("external_reference", sa.String(100)),
        ],
        "order_items": [
            sa.Column("cake_message_acknowledged_at", sa.DateTime()),
            sa.Column("unavailable_resolution", sa.JSON()),
        ],
    }


def upgrade():
    for table, additions in columns().items():
        for column in additions:
            op.add_column(table, column)
    with op.batch_alter_table("refunds") as batch:
        batch.create_foreign_key("fk_refunds_order_item_id", "order_items", ["order_item_id"], ["id"])
    op.create_index("uq_refunds_external_reference", "refunds", ["external_reference"], unique=True)


def downgrade():
    op.drop_index("uq_refunds_external_reference", table_name="refunds")
    with op.batch_alter_table("refunds") as batch:
        batch.drop_constraint("fk_refunds_order_item_id", type_="foreignkey")
    for table, additions in reversed(list(columns().items())):
        with op.batch_alter_table(table) as batch:
            for column in reversed(additions):
                batch.drop_column(column.name)
