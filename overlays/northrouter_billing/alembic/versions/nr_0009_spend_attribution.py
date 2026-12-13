"""Restate spend attribution: copy each charge's billed model into the ledger columns.

``nr_0004_cad_fx`` added ``provider``/``instance``/``model`` to ``nr_ledger_entries``
but restated no history, so every consume row written before that migration reads
as unattributed in the spend breakdowns even though each charge already recorded
its billed model in ``metadata_json``. This copies that record into the columns.
Amounts are untouched. Rows with no billed block (manual write-offs, smoke keys
without billing metadata) stay unattributed, which is the truth.

Revision ID: nr_0009_spend_attribution
Revises: nr_0008_notification_backoff
"""

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0009_spend_attribution"
down_revision: str | None = "nr_0008_notification_backoff"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("provider", "instance", "model")


def backfill_spend_attribution(conn: sa.Connection) -> int:
    """Fill the attribution columns of every unattributed consume row from its own metadata.

    Idempotent: only rows whose ``provider`` is still NULL are considered, and the
    update re-checks it, so a second run restates nothing. Returns the row count.
    """
    rows = conn.execute(
        sa.text(
            "SELECT id, metadata_json FROM nr_ledger_entries"
            " WHERE type = 'consume' AND provider IS NULL AND metadata_json IS NOT NULL"
        )
    ).fetchall()
    updates: list[dict[str, Any]] = []
    for row_id, metadata_json in rows:
        try:
            metadata = json.loads(metadata_json)
        except (TypeError, ValueError):
            continue
        billed = metadata.get("billed") if isinstance(metadata, dict) else None
        if not isinstance(billed, dict):
            continue
        values = {name: billed.get(name) for name in _COLUMNS}
        if not all(isinstance(value, str) and value for value in values.values()):
            continue
        updates.append(
            {"id": row_id, "provider": values["provider"], "instance": values["instance"], "model": values["model"]}
        )
    if not updates:
        return 0
    conn.execute(
        sa.text(
            "UPDATE nr_ledger_entries SET provider = :provider, instance = :instance, model = :model"
            " WHERE id = :id AND provider IS NULL"
        ),
        updates,
    )
    return len(updates)


def upgrade() -> None:
    backfill_spend_attribution(op.get_bind())


def downgrade() -> None:
    # The restated values came from the rows' own billed metadata; erasing them
    # would only re-break the breakdowns. Nothing to undo.
    pass
