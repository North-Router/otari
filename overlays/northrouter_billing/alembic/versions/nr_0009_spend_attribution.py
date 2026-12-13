"""Restate spend attribution: copy each charge's billed model into the ledger columns.

``nr_0004_cad_fx`` added ``provider``/``instance``/``model`` to ``nr_ledger_entries``
but restated no history, so every consume row written before that migration reads
as unattributed in the spend breakdowns even though each charge already recorded
its billed model in ``metadata_json``. This copies that record into the columns.
``instance`` is copied when it is present and left NULL when not, matching what the
live writer stores. Amounts are untouched. Rows whose billed block is missing or
unusable (code execution and gateway-tool calls, which pay for tools only) stay
unattributed, which is the truth.

The rewrite runs inside the migration's transaction; on SQLite that holds the
write lock against live billing until it completes.

Rows restated here may predate CAD credits and hold USD-unit amounts; the
``/me/spend`` read restates those at the newest stored rate (issue #42), so this
migration and that change ship together.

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
# The widest value each attribution column accepts (models.py); a value that does
# not fit is skipped rather than truncated, so PostgreSQL never aborts the upgrade.
_MAX_LEN = {"provider": 128, "instance": 128, "model": 255}
# Metadata is read and written in chunks so the migration's memory stays bounded.
_BATCH = 5000


def backfill_spend_attribution(conn: sa.Connection) -> int:
    """Fill the attribution columns of every unattributed consume row from its own metadata.

    Idempotent: only rows whose ``provider`` is still NULL are considered, and the
    update re-checks it, so a second run restates nothing. Returns the row count.
    """
    ids = list(
        conn.execute(
            sa.text(
                "SELECT id FROM nr_ledger_entries"
                " WHERE type = 'consume' AND provider IS NULL AND metadata_json IS NOT NULL"
                " ORDER BY id"
            )
        ).scalars()
    )
    select_chunk = sa.text("SELECT id, metadata_json FROM nr_ledger_entries WHERE id IN :ids").bindparams(
        sa.bindparam("ids", expanding=True)
    )
    update_chunk = sa.text(
        "UPDATE nr_ledger_entries SET provider = :provider, instance = :instance, model = :model"
        " WHERE id = :id AND provider IS NULL"
    )
    restated = 0
    for start in range(0, len(ids), _BATCH):
        rows = conn.execute(select_chunk, {"ids": ids[start : start + _BATCH]}).fetchall()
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
            # The live writer attributes a charge even when it recorded no instance,
            # so only provider and model are required; instance stays NULL when absent.
            if not (isinstance(values["provider"], str) and values["provider"]) or not (
                isinstance(values["model"], str) and values["model"]
            ):
                continue
            if not (isinstance(values["instance"], str) and values["instance"]):
                values["instance"] = None
            if any(value is not None and len(value) > _MAX_LEN[name] for name, value in values.items()):
                continue
            updates.append({"id": row_id, **values})
        if updates:
            conn.execute(update_chunk, updates)
            restated += len(updates)
    return restated


def upgrade() -> None:
    restated = backfill_spend_attribution(op.get_bind())
    print(f"nr_0009: restated spend attribution on {restated} ledger rows")


def downgrade() -> None:
    # The restated values came from the rows' own billed metadata; erasing them
    # would only re-break the breakdowns. Nothing to undo.
    pass
