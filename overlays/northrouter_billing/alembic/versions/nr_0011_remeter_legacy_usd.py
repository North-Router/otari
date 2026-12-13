"""Re-meter nr_0010's stamped rows at the newest stored rate, so the ledger uniformly means credits = CAD.

Credits are CAD. The pre-CAD meter charged one credit per USD dollar: a US$0.76 call
debited 0.76 credits because nothing converted it. ``nr_0010_legacy_usd_source`` wrote
that truth down (``source_currency='USD'``, ``source_amount`` equal to the credits,
``fx_rate`` 1) without touching an amount, so the ledger still reconciled to every
balance. This migration finishes the stamp: it applies the newest stored USD->CAD rate
to exactly those rows, so ``amount`` becomes what the call costs in credits, ``fx_rate``
records the rate applied, and the original credit figure stays recoverable as
``source_amount``. Each org's balance moves by the total extra credits its re-metered
rows now cost, and a balance that ends negative is allowed: uniform accounting is the
product decision, and the shortfall is visible rather than hidden.

The rate is read the way ``fx.latest_rate()`` reads it (newest ``fetched_at`` first,
then ``id``), so the rows are re-metered at the rate a new charge would apply. The
migration fails closed when stamped rows exist but no rate has ever been stored; a
ledger with nothing to re-meter needs no rate, which is what lets the chain run on a
fresh database.

``fx_rate_id`` stays NULL: no new ``nr_fx_rates`` row is applied, and the NULL beside
an ``fx_rate`` that is no longer 1 is the downgrade signature. A live-written charge
always names its rate row, so it can never carry that signature.

:func:`unremeter_legacy_usd` reverses exactly while the rate it recomputes is the one
this migration applied: amounts go back to ``source_amount``, ``fx_rate`` back to 1,
and each org's balance gets its delta back. It cannot undo a post-cutover charge:
those carry ``fx_rate_id`` and never match, so the only rows it could mistake are
ones re-metered at the identical rate after the fact, which cannot happen.

Revision ID: nr_0011_remeter_legacy_usd
Revises: nr_0010_legacy_usd_source
"""

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0011_remeter_legacy_usd"
down_revision: str | None = "nr_0010_legacy_usd_source"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY_SCALE = Decimal("0.000001")
_RATE_SCALE = Decimal("0.0000000001")
# The nr_0010 stamp signature: USD source, no rate row applied, rate 1. A live-written
# row always names its rate row, so fx_rate_id IS NULL is what keeps the two apart.
_TARGET = "type = 'consume' AND source_currency = 'USD' AND fx_rate = 1 AND fx_rate_id IS NULL"
# The same rows after re-metering: the applied rate is no longer 1. A fresh nr_0010
# stamp still reads fx_rate = 1 and is excluded.
_REMETERED = "type = 'consume' AND source_currency = 'USD' AND fx_rate_id IS NULL AND fx_rate <> 1"
# The summary line names at most this many org deltas; the rest are counted.
_LOGGED_ORGS = 20


def _money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)


def _decimal(value: Any) -> Decimal:
    # A raw SELECT hands back whatever the driver decoded: Decimal on PostgreSQL,
    # float on SQLite. Going through str normalizes both without binary-float drift.
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _latest_usd_cad_rate(conn: sa.Connection) -> Decimal:
    """The newest stored USD->CAD rate, read the way ``fx.latest_rate()`` reads it.

    Raises:
        RuntimeError: no rate has ever been stored. Re-metering must not guess one.

    """
    row = conn.execute(
        sa.text(
            "SELECT rate FROM nr_fx_rates"
            " WHERE from_currency = 'USD' AND to_currency = 'CAD'"
            " ORDER BY fetched_at DESC, id DESC"
            " LIMIT 1"
        )
    ).first()
    if row is None:
        raise RuntimeError("nr_0011: no USD->CAD exchange rate is stored; store one before re-metering legacy rows")
    return _decimal(row[0]).quantize(_RATE_SCALE, rounding=ROUND_HALF_UP)


def remeter_legacy_usd(conn: sa.Connection) -> tuple[Decimal | None, int, dict[Any, Decimal]]:
    """Re-meter every nr_0010 stamp at the newest stored rate.

    Returns ``(rate, row count, per-org deltas)``; ``rate`` is ``None`` when there was
    nothing to re-meter, and no rate is needed then. A per-org delta is the extra
    credits the re-metered rows cost, ``source_amount * rate - amount`` summed over
    them, which the caller subtracts from the org's balance.

    Idempotent in effect: the update leaves no target row reading ``fx_rate = 1``, so
    a second run re-meters nothing.
    """
    rows = conn.execute(
        sa.text(f"SELECT org_id, amount, source_amount FROM nr_ledger_entries WHERE {_TARGET}")
    ).fetchall()
    if not rows:
        return None, 0, {}
    rate = _latest_usd_cad_rate(conn)
    deltas: dict[Any, Decimal] = {}
    for org_id, amount, source_amount in rows:
        delta = _money(_decimal(source_amount) * rate) - _decimal(amount)
        deltas[org_id] = _money(deltas.get(org_id, Decimal("0")) + delta)
    updated = conn.execute(
        sa.text(
            # ROUND to the money scale is half-up on PostgreSQL, matching _money for
            # these positive amounts, so the SQL amount and the Python delta agree.
            f"UPDATE nr_ledger_entries SET amount = ROUND(source_amount * {rate:f}, 6), fx_rate = {rate:f}"
            f" WHERE {_TARGET}"
        )
    ).rowcount
    for org_id, delta in deltas.items():
        # The delta is inlined as exact decimal text and rounded to the money scale,
        # so a float-backed SQLite balance lands on the same figure PostgreSQL keeps.
        conn.execute(
            sa.text(f"UPDATE nr_orgs SET balance = ROUND(balance - ({delta:f}), 6) WHERE id = :org_id"),
            {"org_id": org_id},
        )
    return rate, updated, deltas


def unremeter_legacy_usd(conn: sa.Connection) -> int:
    """Undo :func:`remeter_legacy_usd`: restore the rate-1 stamps and give the deltas back.

    The rate is recomputed the same way, so the reversal is exact only while it is
    still the newest one; see the module docstring for why no other row can match.
    """
    candidates = conn.execute(
        sa.text(f"SELECT org_id, amount, source_amount, fx_rate FROM nr_ledger_entries WHERE {_REMETERED}")
    ).fetchall()
    if not candidates:
        return 0
    rate = _latest_usd_cad_rate(conn)
    deltas: dict[Any, Decimal] = {}
    for org_id, amount, source_amount, fx_rate in candidates:
        if _decimal(fx_rate) != rate:
            continue
        delta = _decimal(amount) - _decimal(source_amount)
        deltas[org_id] = _money(deltas.get(org_id, Decimal("0")) + delta)
    updated = conn.execute(
        sa.text(
            "UPDATE nr_ledger_entries SET amount = source_amount, fx_rate = 1"
            f" WHERE type = 'consume' AND source_currency = 'USD' AND fx_rate_id IS NULL AND fx_rate = {rate:f}"
        )
    ).rowcount
    for org_id, delta in deltas.items():
        conn.execute(
            sa.text(f"UPDATE nr_orgs SET balance = ROUND(balance + ({delta:f}), 6) WHERE id = :org_id"),
            {"org_id": org_id},
        )
    return updated


def upgrade() -> None:
    rate, remetered, deltas = remeter_legacy_usd(op.get_bind())
    if rate is None:
        print("nr_0011: no stamped pre-CAD ledger rows to re-meter")
        return
    shown = ", ".join(f"{org_id}:{delta}" for org_id, delta in list(deltas.items())[:_LOGGED_ORGS])
    if len(deltas) > _LOGGED_ORGS:
        shown += f", ... ({len(deltas)} orgs in total)"
    print(f"nr_0011: re-metered {remetered} pre-CAD ledger rows at rate {rate.normalize():f}; balance deltas: {shown}")


def downgrade() -> None:
    unremeter_legacy_usd(op.get_bind())
