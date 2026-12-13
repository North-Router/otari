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

Only ``scope = 'general'`` rows are re-metered. Free-tier lot draws and ``absorbed``
rows carry a non-general scope and never touched the paid balance
(``adapter.post_ledger`` moves the balance only for ``general``), so re-metering them
would charge paid credits for usage free credit covered and break lot reconciliation
(lot amount minus remaining against the sum of its draws). They keep their rate-1
stamp; ``get_my_spend`` still estimates them from ``source_amount``.

The rate is read the way ``fx.latest_rate()`` reads it (newest ``fetched_at`` first,
then ``id``), so the rows are re-metered at the rate a new charge would apply, and the
rate row's identity is logged for the audit trail. The migration fails closed when
general stamped rows exist but no rate has ever been stored; a ledger with nothing to
re-meter needs no rate, which is what lets the chain run on a fresh database.

Amounts are computed row by row in Python (Decimal, half-up to the money scale) and
written back with bound per-row updates, so the stored amount and the summed balance
delta agree by construction on every backend: SQL ``ROUND`` over a float-backed
SQLite column can land the other way on an exact tie.

``fx_rate_id`` stays NULL: no new ``nr_fx_rates`` row is applied, and the NULL beside
an ``fx_rate`` that is no longer 1 is the downgrade signature. A live-written USD
charge always names its rate row, so it can never carry that signature; live CAD rows
have ``fx_rate_id`` NULL too but are excluded by ``source_currency = 'USD'``. An
operator hand-stamping a row by hand must set ``fx_rate_id`` or the row will look like
this migration's work.

:func:`unremeter_legacy_usd` needs no rate at all: every re-metered row carries its
own ``amount`` and ``source_amount``, so the reversal restores ``amount =
source_amount`` and ``fx_rate = 1`` from the row's own values and returns each org's
balance. It refuses (rather than silently skipping) if the candidate rows carry more
than one distinct ``fx_rate``, which would mean something outside this migration
shares the signature.

If the newest rate is exactly 1, re-metering is a no-op in effect (delta 0) and the
rows keep matching the target predicate; nothing is double-charged.

Revision ID: nr_0011_remeter_legacy_usd
Revises: nr_0010_legacy_usd_source
"""

import uuid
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
# The nr_0010 stamp signature on paid-balance rows: USD source, no rate row applied,
# rate 1. A live-written USD charge always names its rate row, so fx_rate_id IS NULL
# is what keeps the two apart; scoped (free-tier / absorbed) rows never moved the paid
# balance and stay stamped.
_TARGET = (
    "type = 'consume' AND scope = 'general' AND source_currency = 'USD'"
    " AND fx_rate = 1 AND fx_rate_id IS NULL AND source_amount = amount"
)
# The same rows after re-metering: the applied rate is no longer 1. A fresh nr_0010
# stamp still reads fx_rate = 1 and is excluded.
_REMETERED = (
    "type = 'consume' AND scope = 'general' AND source_currency = 'USD' AND fx_rate_id IS NULL AND fx_rate <> 1"
)
# The summary line names at most this many org deltas; the rest are counted.
_LOGGED_ORGS = 20


def _money(value: Decimal) -> Decimal:
    return value.quantize(_MONEY_SCALE, rounding=ROUND_HALF_UP)


def _org_key(value: Any) -> uuid.UUID:
    """A raw SELECT hands back a UUID on PostgreSQL but the stored hex string on SQLite."""
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _org_bind(conn: sa.Connection, key: uuid.UUID) -> str:
    """How an org id must be bound in raw SQL for this dialect's storage format."""
    return key.hex if conn.dialect.name == "sqlite" else str(key)


def _decimal(value: Any) -> Decimal:
    # A raw SELECT hands back whatever the driver decoded: Decimal on PostgreSQL,
    # float on SQLite. Going through str normalizes both without binary-float drift.
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _latest_usd_cad_rate(conn: sa.Connection) -> tuple[Decimal, dict[str, Any]]:
    """The newest stored USD->CAD rate and its provenance, read the way ``fx.latest_rate()`` reads it.

    Returns ``(rate, provenance)`` where provenance carries the rate row's ``id``,
    ``fetched_at``, ``confirmed_at``, ``source`` and ``margin_percent`` for the log.

    Raises:
        RuntimeError: no rate has ever been stored. Re-metering must not guess one.

    """
    row = conn.execute(
        sa.text(
            "SELECT id, rate, fetched_at, confirmed_at, source, margin_percent FROM nr_fx_rates"
            " WHERE from_currency = 'USD' AND to_currency = 'CAD'"
            " ORDER BY fetched_at DESC, id DESC"
            " LIMIT 1"
        )
    ).first()
    if row is None:
        raise RuntimeError("nr_0011: no USD->CAD exchange rate is stored; store one before re-metering legacy rows")
    rate = _decimal(row[1]).quantize(_RATE_SCALE, rounding=ROUND_HALF_UP)
    return rate, {"id": row[0], "fetched_at": row[2], "confirmed_at": row[3], "source": row[4], "margin": row[5]}


def remeter_legacy_usd(conn: sa.Connection) -> tuple[Decimal | None, int, dict[Any, Decimal]]:
    """Re-meter every general-scope nr_0010 stamp at the newest stored rate.

    Returns ``(rate, row count, per-org deltas)``; ``rate`` is ``None`` when there was
    nothing to re-meter, and no rate is needed then. A per-org delta is the extra
    credits the re-metered rows cost, ``source_amount * rate - amount`` summed over
    them, which the caller subtracts from the org's balance.

    Each row's new amount is computed here and written back with the same value the
    delta uses, so stored amounts and balance movement agree by construction. The
    per-row UPDATE re-checks the target predicate, so a row that stopped matching
    between SELECT and UPDATE is left alone and out of the delta.
    """
    rows = conn.execute(
        sa.text(f"SELECT id, org_id, amount, source_amount FROM nr_ledger_entries WHERE {_TARGET}")
    ).fetchall()
    if not rows:
        return None, 0, {}
    rate, provenance = _latest_usd_cad_rate(conn)
    deltas: dict[Any, Decimal] = {}
    updated = 0
    for row_id, org_id, amount, source_amount in rows:
        new_amount = _money(_decimal(source_amount) * rate)
        changed = conn.execute(
            sa.text(
                f"UPDATE nr_ledger_entries SET amount = :new_amount, fx_rate = :rate WHERE id = :row_id AND {_TARGET}"
            ),
            # Bound as exact decimal text: SQLite rejects Decimal parameters outright,
            # and both backends coerce the string to their numeric column exactly.
            {"new_amount": f"{new_amount:f}", "rate": f"{rate:f}", "row_id": row_id},
        ).rowcount
        if not changed:
            continue
        key = _org_key(org_id)
        deltas[key] = _money(deltas.get(key, Decimal("0")) + (new_amount - _decimal(amount)))
        updated += 1
    for org_id, delta in deltas.items():
        bind = {"org_id": _org_bind(conn, org_id)}
        before = conn.execute(sa.text("SELECT balance FROM nr_orgs WHERE id = :org_id"), bind).scalar()
        # The delta is inlined as exact decimal text and rounded to the money scale,
        # so a float-backed SQLite balance lands on the same figure PostgreSQL keeps.
        # RETURNING (PostgreSQL, SQLite 3.35+) reports the stored balance itself, so
        # the log cannot disagree with the row.
        after = conn.execute(
            sa.text(
                f"UPDATE nr_orgs SET balance = ROUND(balance - ({delta:f}), 6) WHERE id = :org_id RETURNING balance"
            ),
            bind,
        ).scalar()
        # Every moved org is logged with before and after: the funds gate refuses at
        # min_available, not zero, so a zero-only line would miss orgs left unusable.
        print(f"nr_0011: org {org_id} balance {before} -> {after} (delta {delta}); no mail is sent")
    print(
        f"nr_0011: rate row {provenance['id']} fetched_at={provenance['fetched_at']} "
        f"confirmed_at={provenance['confirmed_at']} source={provenance['source']} margin={provenance['margin']}"
    )
    return rate, updated, deltas


def unremeter_legacy_usd(conn: sa.Connection) -> int:
    """Undo :func:`remeter_legacy_usd` from each row's own values; no rate lookup needed.

    Raises:
        RuntimeError: candidate rows carry more than one distinct ``fx_rate``, which
        would mean something outside this migration shares the signature.

    """
    candidates = conn.execute(
        sa.text(f"SELECT id, org_id, amount, source_amount, fx_rate FROM nr_ledger_entries WHERE {_REMETERED}")
    ).fetchall()
    if not candidates:
        return 0
    distinct_rates = {_decimal(row[4]) for row in candidates}
    if len(distinct_rates) > 1:
        raise RuntimeError(
            f"nr_0011 downgrade: candidates carry {len(distinct_rates)} distinct fx_rates "
            f"{sorted(str(r) for r in distinct_rates)}; refusing to guess which are this migration's"
        )
    deltas: dict[Any, Decimal] = {}
    updated = 0
    for row_id, org_id, amount, source_amount, _fx_rate in candidates:
        changed = conn.execute(
            sa.text(
                f"UPDATE nr_ledger_entries SET amount = source_amount, fx_rate = 1 WHERE id = :row_id AND {_REMETERED}"
            ),
            {"row_id": row_id},
        ).rowcount
        if not changed:
            continue
        key = _org_key(org_id)
        deltas[key] = _money(deltas.get(key, Decimal("0")) + (_decimal(amount) - _decimal(source_amount)))
        updated += 1
    for org_id, delta in deltas.items():
        conn.execute(
            sa.text(f"UPDATE nr_orgs SET balance = ROUND(balance + ({delta:f}), 6) WHERE id = :org_id"),
            {"org_id": _org_bind(conn, org_id)},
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
