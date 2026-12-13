"""Stamp pre-CAD consume rows as USD source at rate 1, so the ledger says what it paid.

Rows written before ``nr_0004_cad_fx`` carry USD-unit amounts with a NULL
``source_currency``, because this deployment's balances were CAD-native throughout and
never ran the balance cutover. Nothing on those rows says the amount is a USD figure, so
every reader had to infer it from the NULL and each reader could infer something
different: the dashboard read it as CAD, the spend route read it as USD.

This writes the inference down instead. Each such row records that it paid a USD source
amount equal to its credits at a rate of 1, which is exactly what happened: a US$0.76
call debited 0.76 credits because nothing converted it. Amounts are untouched, so the
ledger still reconciles to every balance and to ``/me/ledger``.

The stamp skips any consume row whose metadata carries an ``"fx"`` audit. That key
dates from ``d864bcf85`` itself, which also deliberately left mixed-currency charges
unstamped until ``88dbe536a`` fixed it, so a NULL-source row that has it is either one
of those rows or a later stamping failure — in neither case is guessing USD at rate 1
correct. Such rows are counted and logged; they stay NULL, and the spend route refuses
to estimate a group that contains them. (If one matters, its metadata holds enough to
stamp it properly by hand.)

``fx_rate_id`` stays NULL: no ``nr_fx_rates`` row was applied, and rate 1 here is an
absence of conversion rather than a stored quote. That keeps a stamped row
distinguishable from a live-written one, which always names its rate row.

Revision ID: nr_0010_legacy_usd_source
Revises: nr_0009_spend_attribution
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0010_legacy_usd_source"
down_revision: str | None = "nr_0009_spend_attribution"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Pre-CAD charge metadata never carried an "fx" audit. A NULL-source row that has one
# is a mixed-currency row from the d864bcf85 window or a stamping failure; skip both.
# The explicit "metadata_json IS NULL OR" in the UPDATE is what keeps NULL metadata in.
_HAS_FX_AUDIT = "metadata_json LIKE '%\"fx\":%'"


def stamp_legacy_usd_source(conn: sa.Connection) -> int:
    """Record USD source at rate 1 on every pre-CAD consume row; return the row count.

    Idempotent: only rows whose ``source_currency`` is still NULL are touched. Rows
    whose metadata carries an ``"fx"`` audit are skipped and logged — they are not
    pre-CAD rows, and leaving them NULL keeps the spend route honest about them.
    """
    skipped = conn.execute(
        sa.text(
            "SELECT count(*) FROM nr_ledger_entries"
            " WHERE type = 'consume' AND source_currency IS NULL"
            f" AND {_HAS_FX_AUDIT}"
        )
    ).scalar_one()
    if skipped:
        print(f"nr_0010: WARNING {skipped} NULL-source consume rows carry an fx audit and were not stamped")
    result = conn.execute(
        sa.text(
            "UPDATE nr_ledger_entries"
            " SET source_currency = 'USD', source_amount = amount, fx_rate = 1"
            " WHERE type = 'consume' AND source_currency IS NULL"
            f" AND (metadata_json IS NULL OR NOT {_HAS_FX_AUDIT})"
        )
    )
    return result.rowcount


def unstamp_legacy_usd_source(conn: sa.Connection) -> int:
    """Undo :func:`stamp_legacy_usd_source`: clear exactly the rows it could have stamped.

    ``source_amount = amount`` pins the predicate to rate-1 stamps: a live-written
    USD row always names its rate row and never matches, and a mis-stamped row
    reverts to NULL, which is where the stamp found it.
    """
    result = conn.execute(
        sa.text(
            "UPDATE nr_ledger_entries"
            " SET source_currency = NULL, source_amount = NULL, fx_rate = NULL"
            " WHERE type = 'consume' AND source_currency = 'USD' AND fx_rate = 1"
            " AND fx_rate_id IS NULL AND source_amount = amount"
        )
    )
    return result.rowcount


def upgrade() -> None:
    stamped = stamp_legacy_usd_source(op.get_bind())
    print(f"nr_0010: stamped {stamped} pre-CAD ledger rows as USD source at rate 1")


def downgrade() -> None:
    unstamp_legacy_usd_source(op.get_bind())
