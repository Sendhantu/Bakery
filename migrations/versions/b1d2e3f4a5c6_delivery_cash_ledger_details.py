"""delivery cash ledger details and collection tracking

Revision ID: b1d2e3f4a5c6
Revises: 2f6e6d756754
Create Date: 2026-10-12 02:30:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "b1d2e3f4a5c6"
down_revision = "2f6e6d756754"
branch_labels = None
depends_on = None


def _column_names(inspector, table):
    return {col["name"] for col in inspector.get_columns(table)}


def _index_names(inspector, table):
    return {idx["name"] for idx in inspector.get_indexes(table)}


def _unique_names(inspector, table):
    return {uc["name"] for uc in inspector.get_unique_constraints(table)}


def _fk_names(inspector, table):
    return {fk["name"] for fk in inspector.get_foreign_keys(table)}


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    ledger_cols = _column_names(inspector, "delivery_cash_ledger")
    ledger_additions = [
        ("previous_balance", sa.Column("previous_balance", sa.Numeric(10, 2))),
        ("order_due", sa.Column("order_due", sa.Numeric(10, 2))),
        (
            "status",
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="VERIFIED",
            ),
        ),
        ("transaction_ref", sa.Column("transaction_ref", sa.String(length=64))),
        ("received_by", sa.Column("received_by", sa.String(length=120))),
        ("reference", sa.Column("reference", sa.String(length=120))),
        ("verified_by", sa.Column("verified_by", sa.Integer())),
        ("verified_at", sa.Column("verified_at", sa.DateTime())),
    ]
    for name, column in ledger_additions:
        if name not in ledger_cols:
            op.add_column("delivery_cash_ledger", column)

    # Backfill any rows created before the status column had a default.
    op.execute(
        "UPDATE delivery_cash_ledger SET status = 'VERIFIED' "
        "WHERE status IS NULL OR status = ''"
    )

    ledger_indexes = _index_names(inspector, "delivery_cash_ledger")
    if "idx_delivery_cash_status" not in ledger_indexes:
        op.create_index(
            "idx_delivery_cash_status", "delivery_cash_ledger", ["status"]
        )

    ledger_uniques = _unique_names(inspector, "delivery_cash_ledger")
    if "uq_delivery_cash_transaction_ref" not in ledger_uniques:
        op.create_unique_constraint(
            "uq_delivery_cash_transaction_ref",
            "delivery_cash_ledger",
            ["transaction_ref"],
        )

    ledger_fks = _fk_names(inspector, "delivery_cash_ledger")
    if "fk_delivery_cash_verified_by" not in ledger_fks:
        op.create_foreign_key(
            "fk_delivery_cash_verified_by",
            "delivery_cash_ledger",
            "users",
            ["verified_by"],
            ["id"],
        )

    agent_cols = _column_names(inspector, "delivery_agents")
    if "cash_status" not in agent_cols:
        op.add_column(
            "delivery_agents",
            sa.Column(
                "cash_status",
                sa.String(length=30),
                nullable=False,
                server_default="COLLECTION_PENDING",
            ),
        )
    else:
        # Column may have been auto-created as nullable by the dev schema sync.
        op.execute(
            "UPDATE delivery_agents SET cash_status = 'COLLECTION_PENDING' "
            "WHERE cash_status IS NULL OR cash_status = ''"
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    ledger_fks = _fk_names(inspector, "delivery_cash_ledger")
    if "fk_delivery_cash_verified_by" in ledger_fks:
        op.drop_constraint(
            "fk_delivery_cash_verified_by",
            "delivery_cash_ledger",
            type_="foreignkey",
        )

    ledger_uniques = _unique_names(inspector, "delivery_cash_ledger")
    if "uq_delivery_cash_transaction_ref" in ledger_uniques:
        op.drop_constraint(
            "uq_delivery_cash_transaction_ref",
            "delivery_cash_ledger",
            type_="unique",
        )

    ledger_indexes = _index_names(inspector, "delivery_cash_ledger")
    if "idx_delivery_cash_status" in ledger_indexes:
        op.drop_index("idx_delivery_cash_status", table_name="delivery_cash_ledger")

    ledger_cols = _column_names(inspector, "delivery_cash_ledger")
    for name in (
        "verified_at",
        "verified_by",
        "reference",
        "received_by",
        "transaction_ref",
        "status",
        "order_due",
        "previous_balance",
    ):
        if name in ledger_cols:
            op.drop_column("delivery_cash_ledger", name)

    agent_cols = _column_names(inspector, "delivery_agents")
    if "cash_status" in agent_cols:
        op.drop_column("delivery_agents", "cash_status")
