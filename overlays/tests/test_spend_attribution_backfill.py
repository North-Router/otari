"""The nr_0009 backfill: consume rows regain their billed model from metadata, amounts untouched."""

import importlib.util
import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from northrouter_billing.models import NrLedgerEntry, NrOrg


def _backfill_module() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "northrouter_billing"
        / "alembic"
        / "versions"
        / "nr_0009_spend_attribution.py"
    )
    spec = importlib.util.spec_from_file_location("nr_0009_spend_attribution", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BILLED = '{"billed":{"instance":"lan_5080","model":"google/gemma-4-12b","open_weights":true,"provider":"openai"}}'


@pytest.mark.asyncio
async def test_backfill_restates_billed_columns_once_and_leaves_the_rest(db: AsyncSession) -> None:
    backfill = _backfill_module()
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.000000"))
    db.add(org)
    await db.flush()

    def entry(ref: str, metadata: str | None, provider: str | None = None) -> NrLedgerEntry:
        return NrLedgerEntry(
            org_id=org.id,
            type="consume",
            amount=Decimal("1.000000"),
            ref=ref,
            metadata_json=metadata,
            provider=provider,
        )

    db.add_all(
        [
            entry("charge:billed", BILLED),
            entry("charge:no-billed", '{"lot_id":"x"}'),
            entry("charge:broken", "{not json"),
            entry("charge:none", None),
            entry("charge:already", BILLED, provider="openai"),
        ]
    )
    await db.commit()

    def run(session: Any) -> int:
        return backfill.backfill_spend_attribution(session.connection())

    assert await db.run_sync(run) == 1

    rows = {row.ref: row for row in await db.scalars(select(NrLedgerEntry).order_by(NrLedgerEntry.ref))}
    filled = rows["charge:billed"]
    assert (filled.provider, filled.instance, filled.model) == ("openai", "lan_5080", "google/gemma-4-12b")
    for ref in ("charge:no-billed", "charge:broken", "charge:none"):
        assert rows[ref].provider is None and rows[ref].instance is None and rows[ref].model is None
    assert rows["charge:already"].provider == "openai"  # the provider IS NULL guard leaves it alone
    assert rows["charge:already"].instance is None and rows["charge:already"].model is None
    assert all(row.amount == Decimal("1.000000") for row in rows.values())  # amounts untouched

    # Idempotent: a second run restates nothing.
    assert await db.run_sync(run) == 0


@pytest.mark.asyncio
async def test_backfill_attributes_rows_without_an_instance_and_skips_unusable_values(
    db: AsyncSession,
) -> None:
    backfill = _backfill_module()
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.000000"))
    db.add(org)
    await db.flush()

    def entry(ref: str, metadata: str) -> NrLedgerEntry:
        return NrLedgerEntry(
            org_id=org.id,
            type="consume",
            amount=Decimal("1.000000"),
            ref=ref,
            metadata_json=metadata,
        )

    long_model = "m" * 256
    db.add_all(
        [
            # Charges billed without an instance: attributed with instance left NULL,
            # as the live writer stores them (batches, deferred jobs, pre-2026-11-30 rows).
            entry("charge:null-instance", '{"billed":{"instance":null,"model":"gpt-x","provider":"openai"}}'),
            entry("charge:no-instance-key", '{"billed":{"model":"claude-y","provider":"anthropic"}}'),
            # A charge split across rows: every row carries the billed block.
            entry(
                "charge:tools-part",
                '{"billed":{"instance":"lan_5080","model":"gemma","provider":"openai"},"part":"tools"}',
            ),
            # Unusable values: skipped, never raised, never truncated.
            entry("charge:billed-null", '{"billed":null}'),
            entry("charge:json-list", "[]"),
            entry("charge:json-string", '"x"'),
            entry("charge:empty-model", '{"billed":{"instance":"lan_5080","model":"","provider":"openai"}}'),
            entry(
                "charge:long-model",
                json.dumps({"billed": {"instance": "lan_5080", "model": long_model, "provider": "openai"}}),
            ),
        ]
    )
    await db.commit()

    def run(session: Any) -> int:
        return backfill.backfill_spend_attribution(session.connection())

    assert await db.run_sync(run) == 3

    rows = {row.ref: row for row in await db.scalars(select(NrLedgerEntry).order_by(NrLedgerEntry.ref))}
    null_instance = rows["charge:null-instance"]
    assert (null_instance.provider, null_instance.instance, null_instance.model) == ("openai", None, "gpt-x")
    no_key = rows["charge:no-instance-key"]
    assert (no_key.provider, no_key.instance, no_key.model) == ("anthropic", None, "claude-y")
    tools = rows["charge:tools-part"]
    assert (tools.provider, tools.instance, tools.model) == ("openai", "lan_5080", "gemma")
    for ref in (
        "charge:billed-null",
        "charge:json-list",
        "charge:json-string",
        "charge:empty-model",
        "charge:long-model",
    ):
        assert rows[ref].provider is None and rows[ref].instance is None and rows[ref].model is None

    # Idempotent: a second run restates nothing.
    assert await db.run_sync(run) == 0
