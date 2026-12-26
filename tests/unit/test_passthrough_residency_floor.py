"""The residency floor gate in the pass-through scaffold, unit level.

The scaffold's fold of the request bar with the organization floor decides the
required level before anything is reserved: an unknown bar is refused 400 with
nothing held to give back. A floor above 1 loads attestations before the
reservation too, but the 403 it feeds judges the resolved offering and lands
after the hold, so it refunds. The gate judges the resolved offering, so a
reroute below the floor is refused even though the requested selector may have
been attested.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from any_llm.constants import LLMProvider
from fastapi import HTTPException
from test_passthrough_billing import (
    _HELD,
    _SCAFFOLD,
    _answer,
    _Ledger,
    _patch_ledger,
    _priced,
    _request_args,
)

from gateway.api.routes._passthrough import PassthroughOutcome, run_passthrough
from gateway.core.error_codes import ERROR_CODE_HEADER
from gateway.services.provider_kwargs import ResolvedProvider
from gateway.services.sovereignty import SovereigntyService


def _patch_floor(monkeypatch: pytest.MonkeyPatch, floor: str | None) -> None:
    """Answer the scaffold's floor read with ``floor`` instead of hitting the stub session."""

    async def get_residency_floor(*_args: object, **_kwargs: object) -> str | None:
        return floor

    monkeypatch.setattr(
        f"{_SCAFFOLD}.OrganizationRepository", lambda _db: SimpleNamespace(get_residency_floor=get_residency_floor)
    )


def _patch_attestations(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> list[dict[str, Any]]:
    """Stand in for the attestation load, recording every call it receives."""
    calls: list[dict[str, Any]] = []

    @asynccontextmanager
    async def uow() -> AsyncIterator[tuple[Any, Any]]:
        yield SimpleNamespace(), SimpleNamespace()

    async def attestations(_uow: Any, *, organization_id: Any = None) -> list[Any]:
        calls.append({"organization_id": organization_id})
        return rows

    monkeypatch.setattr(f"{_SCAFFOLD}.create_unit_of_work_with_session", uow)
    monkeypatch.setattr(SovereigntyService, "attestations", staticmethod(attestations))
    return calls


def _attested_row(provider: str, model: str | None, level: int) -> Any:
    return SimpleNamespace(
        organization_id=None,
        provider=provider,
        model=model,
        sovereignty_level=level,
        hosted_in=None,
        operator_jurisdiction=None,
        model_origin=None,
        vetted=False,
    )


def _rejections(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        rows.append(kwargs)

    monkeypatch.setattr(f"{_SCAFFOLD}.log_gateway_rejection", record)
    return rows


def _reserve_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count every ``reserve_budget`` call the scaffold makes from here on.

    Wraps the stub ``_patch_ledger`` installed, so a refusal that fires before any
    hold is taken proves it by the count being empty, not by an empty refund list.
    """
    import importlib

    calls: list[int] = []
    previous = getattr(importlib.import_module(_SCAFFOLD), "reserve_budget")

    async def reserve(*args: object, **kwargs: object) -> Any:
        calls.append(1)
        return await previous(*args, **kwargs)

    monkeypatch.setattr(f"{_SCAFFOLD}.reserve_budget", reserve)
    return calls


@pytest.mark.asyncio
async def test_a_floor_with_no_attestation_refuses_403_refunded_and_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, "domestic")
    calls = _patch_attestations(monkeypatch, [])
    rejections = _rejections(monkeypatch)

    with pytest.raises(HTTPException) as raised:
        await run_passthrough(**_request_args(_answer))

    assert raised.value.status_code == 403
    assert "This organization's residency policy" in str(raised.value.detail)
    # The reservation was already held, so the refusal gives it back.
    assert ledger.refunded == [_HELD]
    assert ledger.settled == []
    assert len(calls) == 1
    assert len(rejections) == 1
    assert rejections[0]["status_code"] == 403
    assert rejections[0]["detail"] == raised.value.detail


@pytest.mark.asyncio
async def test_a_floor_the_resolved_offering_clears_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, "domestic")
    _patch_attestations(monkeypatch, [_attested_row("openai", None, 2)])
    _priced(monkeypatch)

    outcome = await run_passthrough(**_request_args(_answer))

    assert isinstance(outcome, PassthroughOutcome)
    assert ledger.refunded == []
    assert ledger.settled == [Decimal("0.40")]


@pytest.mark.asyncio
async def test_no_floor_loads_no_attestations(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, None)
    calls = _patch_attestations(monkeypatch, [_attested_row("openai", None, 1)])
    _priced(monkeypatch)

    outcome = await run_passthrough(**_request_args(_answer))

    assert isinstance(outcome, PassthroughOutcome)
    # Level 1 is no constraint: the attestation read is skipped entirely.
    assert calls == []
    assert ledger.refunded == []


@pytest.mark.asyncio
async def test_an_unknown_bar_is_refused_400_before_anything_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, None)
    rejections = _rejections(monkeypatch)

    args = _request_args(_answer)
    args["residency"] = "european"
    reserves = _reserve_calls(monkeypatch)
    with pytest.raises(HTTPException) as raised:
        await run_passthrough(**args)

    assert raised.value.status_code == 400
    assert "unknown residency policy" in str(raised.value.detail)
    assert (raised.value.headers or {}).get(ERROR_CODE_HEADER) == "invalid_request"
    # The refusal precedes the reservation: no hold was taken, so none can leak.
    assert reserves == []
    assert ledger.refunded == []
    assert ledger.settled == []
    assert len(rejections) == 1
    assert rejections[0]["status_code"] == 400


@pytest.mark.asyncio
async def test_a_failing_attestation_read_ends_the_request_before_anything_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The early reads run before any hold, so their failure leaves nothing to refund."""
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, "domestic")

    @asynccontextmanager
    async def uow() -> AsyncIterator[tuple[Any, Any]]:
        yield SimpleNamespace(), SimpleNamespace()

    async def down(_uow: Any, *, organization_id: Any = None) -> list[Any]:
        raise RuntimeError("attestation store down")

    monkeypatch.setattr(f"{_SCAFFOLD}.create_unit_of_work_with_session", uow)
    monkeypatch.setattr(SovereigntyService, "attestations", staticmethod(down))
    reserves = _reserve_calls(monkeypatch)

    with pytest.raises(RuntimeError):
        await run_passthrough(**_request_args(_answer))

    assert reserves == []
    assert ledger.refunded == []


@pytest.mark.asyncio
async def test_a_reroute_below_the_floor_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gate judges the resolved offering: the requested selector's attestation does not carry over."""
    ledger = _Ledger()
    _patch_ledger(monkeypatch, ledger)
    _patch_floor(monkeypatch, "domestic")
    # Only the requested model is attested; the reroute lands on an unattested one.
    _patch_attestations(monkeypatch, [_attested_row("openai", "text-embedding-3-small", 3)])

    rerouted = ResolvedProvider(
        instance="openai", provider=LLMProvider.OPENAI, model="rerouted-model", kwargs={"api_key": "sk-test"}
    )
    monkeypatch.setattr(f"{_SCAFFOLD}.resolve_provider_selector", lambda *_a, **_k: rerouted)

    with pytest.raises(HTTPException) as raised:
        await run_passthrough(**_request_args(_answer))

    assert raised.value.status_code == 403
    assert ledger.refunded == [_HELD]
    assert ledger.settled == []
