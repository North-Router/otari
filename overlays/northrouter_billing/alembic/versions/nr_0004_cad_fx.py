"""Count credits in CAD: exchange rates, provider price currencies, and each debit's source amount.

Revision ID: nr_0004_cad_fx
Revises: nr_0003_named_holds
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0004_cad_fx"
down_revision: str | None = "nr_0003_named_holds"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(18, 6)
_RATE = sa.Numeric(20, 10)


def upgrade() -> None:
    op.create_table(
        "nr_fx_rates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("from_currency", sa.String(length=3), nullable=False),
        sa.Column("to_currency", sa.String(length=3), nullable=False),
        sa.Column("rate", _RATE, nullable=False),
        sa.Column("base_rate", _RATE, nullable=False),
        sa.Column("reference_rate", _RATE, nullable=True),
        sa.Column("reference_provider", sa.String(length=32), nullable=True),
        sa.Column("margin_percent", sa.Numeric(9, 4), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("source_ref", sa.String(length=255), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_nr_fx_rates_pair_fetched", "nr_fx_rates", ["from_currency", "to_currency", "fetched_at"])

    op.create_table(
        "nr_price_currencies",
        sa.Column("provider", sa.String(length=128), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("provider"),
    )

    for name, column_type in (
        ("source_amount", _MONEY),
        ("source_currency", sa.String(length=3)),
        ("fx_rate", _RATE),
        ("fx_rate_id", sa.Uuid()),
        ("provider", sa.String(length=128)),
        ("instance", sa.String(length=128)),
        ("model", sa.String(length=255)),
    ):
        op.add_column("nr_ledger_entries", sa.Column(name, column_type, nullable=True))
    op.create_index("ix_nr_ledger_org_type_created", "nr_ledger_entries", ["org_id", "type", "created_at"])

    op.add_column("nr_holds", sa.Column("source_amount", _MONEY, nullable=True))
    op.add_column("nr_holds", sa.Column("source_currency", sa.String(length=3), nullable=True))


def downgrade() -> None:
    op.drop_column("nr_holds", "source_currency")
    op.drop_column("nr_holds", "source_amount")
    op.drop_index("ix_nr_ledger_org_type_created", table_name="nr_ledger_entries")
    for name in ("model", "instance", "provider", "fx_rate_id", "fx_rate", "source_currency", "source_amount"):
        op.drop_column("nr_ledger_entries", name)
    op.drop_table("nr_price_currencies")
    op.drop_index("ix_nr_fx_rates_pair_fetched", table_name="nr_fx_rates")
    op.drop_table("nr_fx_rates")
