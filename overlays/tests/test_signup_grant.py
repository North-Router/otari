"""The signup grant: the one grant the overlay makes on its own, keyed on the organization."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import configure_from_environment
from gateway.models.tenancy import Organization
from northrouter_billing.adapter import NorthRouterBillingAdapter
from northrouter_billing.models import NrCreditLot, NrGrantEvent, NrLedgerEntry, NrOrg, _money
from northrouter_billing.settings import load_settings


def _grant_env(monkeypatch: pytest.MonkeyPatch, amount: str) -> None:
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", amount)
    configure_from_environment()


async def _founded_org(db: AsyncSession, name: str) -> uuid.UUID:
    """A core organization a signup just founded, with no billing row yet."""
    org_id = uuid.uuid4()
    db.add(Organization(id=org_id, name=name, slug=f"{name.lower()}-{org_id.hex[:10]}"))
    await db.flush()
    return org_id


async def _lot(db: AsyncSession, otari_org_id: uuid.UUID) -> NrCreditLot | None:
    return await db.scalar(
        select(NrCreditLot)
        .join(NrOrg, NrOrg.id == NrCreditLot.org_id)
        .where(NrOrg.otari_org_id == otari_org_id)
    )


async def test_signup_grant_lands_one_free_tier_lot(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    _grant_env(monkeypatch, "2.00")
    org_id = await _founded_org(db, "Ada")

    await NorthRouterBillingAdapter(db).on_signup(organization_id=org_id)
    await db.flush()

    nr_org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id))
    assert nr_org is not None
    assert nr_org.balance == _money(Decimal("0"))  # free credit never moves the balance

    lot = await _lot(db, org_id)
    assert lot is not None
    assert lot.scope == "free_tier"
    assert lot.amount == _money(Decimal("2.00"))
    assert lot.remaining == lot.amount
    assert lot.source_ref == f"signup:{org_id}"
    assert lot.expires_at is not None
    expiry = lot.expires_at if lot.expires_at.tzinfo else lot.expires_at.replace(tzinfo=UTC)
    assert datetime.now(UTC) + timedelta(days=364) < expiry < datetime.now(UTC) + timedelta(days=366)

    event = await db.get(NrGrantEvent, f"signup:{org_id}")
    assert event is not None
    assert event.principal == "signup"
    assert event.scope == "free_tier"
    assert event.amount == _money(Decimal("2.00"))

    entries = (await db.scalars(select(NrLedgerEntry).where(NrLedgerEntry.org_id == nr_org.id))).all()
    assert [(entry.type, entry.scope) for entry in entries] == [("grant", "free_tier")]


async def test_signup_grant_credits_one_lot_per_organization(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A redelivered signal replays: an organization can hold the signup grant exactly once."""
    _grant_env(monkeypatch, "2.00")
    org_id = await _founded_org(db, "Ada")
    adapter = NorthRouterBillingAdapter(db)

    await adapter.on_signup(organization_id=org_id)
    await adapter.on_signup(organization_id=org_id)
    await db.flush()

    nr_org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id))
    assert nr_org is not None
    lots = (await db.scalars(select(NrCreditLot).where(NrCreditLot.org_id == nr_org.id))).all()
    assert len(lots) == 1
    assert lots[0].remaining == _money(Decimal("2.00"))


async def test_zero_signup_grant_writes_nothing(db: AsyncSession) -> None:
    """The default is zero: a deployment that wants no signup credit pays no rows for one."""
    assert load_settings().signup_grant_credits == Decimal("0")
    org_id = await _founded_org(db, "Ada")

    await NorthRouterBillingAdapter(db).on_signup(organization_id=org_id)
    await db.flush()

    assert await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id)) is None
    assert await _lot(db, org_id) is None


def test_signup_grant_environment_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NORTHROUTER_BILLING_SERVICE_TOKEN", "x" * 40)
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "-1")
    with pytest.raises(ValueError, match="NORTHROUTER_SIGNUP_GRANT_CREDITS"):
        load_settings()
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "20000")
    with pytest.raises(ValueError, match="NORTHROUTER_SIGNUP_GRANT_CREDITS"):
        load_settings()
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "2.00")
    assert load_settings().signup_grant_credits == Decimal("2.00")
