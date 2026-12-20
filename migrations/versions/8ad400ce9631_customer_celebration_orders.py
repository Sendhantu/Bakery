"""Store per-item celebration and fulfillment information."""

import secrets

from alembic import op
import sqlalchemy as sa

revision = "8ad400ce9631"
down_revision = "72cc905ba104"


def columns():
    return {
        "cart": [
            sa.Column("cake_messages", sa.JSON()),
            sa.Column("unavailable_choice", sa.JSON()),
            sa.Column("box_contents", sa.JSON()),
        ],
        "cake_designs": [sa.Column("share_token", sa.String(64))],
        "products": [
            sa.Column("care_instructions", sa.JSON()),
            sa.Column("personalization_enabled", sa.Boolean()),
            sa.Column("pastry_box_flavour", sa.Boolean()),
            sa.Column("bulk_gift_box", sa.Boolean()),
        ],
        "reviews": [
            sa.Column("photo_url", sa.String(512)),
            sa.Column("photo_ordered_size", sa.String(100)),
        ],
        "orders": [
            sa.Column("gift_details", sa.JSON()),
            sa.Column("bulk_destinations", sa.JSON()),
            sa.Column("collection_code", sa.String(8)),
        ],
        "order_items": [
            sa.Column("cake_messages", sa.JSON()),
            sa.Column("cake_message_edited_at", sa.DateTime()),
            sa.Column("unavailable_choice", sa.JSON()),
            sa.Column("unavailable_offer", sa.JSON()),
            sa.Column("care_instructions", sa.JSON()),
            sa.Column("box_group", sa.String(40)),
        ],
    }


def upgrade():
    for table, new_columns in columns().items():
        for column in new_columns:
            op.add_column(table, column)
    orders = sa.table(
        "orders", sa.column("id"), sa.column("fulfillment_type"), sa.column("collection_code")
    )
    conn = op.get_bind()
    ids = conn.execute(sa.select(orders.c.id).where(orders.c.fulfillment_type == "PICKUP")).scalars().all()
    codes = set()
    for order_id in ids:
        code = secrets.token_hex(4).upper()
        while code in codes:
            code = secrets.token_hex(4).upper()
        codes.add(code)
        conn.execute(orders.update().where(orders.c.id == order_id).values(collection_code=code))
    op.create_index("uq_orders_collection_code", "orders", ["collection_code"], unique=True)
    op.create_index("uq_cake_designs_share_token", "cake_designs", ["share_token"], unique=True)


def downgrade():
    op.drop_index("uq_cake_designs_share_token", table_name="cake_designs")
    op.drop_index("uq_orders_collection_code", table_name="orders")
    for table, new_columns in reversed(list(columns().items())):
        with op.batch_alter_table(table) as batch:
            for column in reversed(new_columns):
                batch.drop_column(column.name)
