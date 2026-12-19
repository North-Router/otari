"""The signup grant: the one grant the overlay makes on its own, keyed on the organization."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conftest import configure_from_environment
from gateway.api.deps.organizations import get_membership_listener
from gateway.core.unit_of_work import UnitOfWork
from gateway.models.tenancy import Organization, User
from gateway.services.tenancy import OrganizationService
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
        select(NrCreditLot).join(NrOrg, NrOrg.id == NrCreditLot.org_id).where(NrOrg.otari_org_id == otari_org_id)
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


async def test_signup_grant_credits_one_lot_per_organization(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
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


# End to end through the real tenancy service: the grant rides the signup's unit of work.


def _service(db: AsyncSession, uow: UnitOfWork) -> OrganizationService:
    return OrganizationService(db, membership_listener=get_membership_listener(uow), uow=uow)


async def _signup(session_factory: async_sessionmaker[AsyncSession], email: str) -> str:
    """Found a tenant the way signup does, and return its organization id."""
    async with session_factory() as db:
        uow = UnitOfWork(db)
        async with uow:
            registration = await _service(db, uow).provision_signup_tenancy(
                email=email, full_name="Ada", billing=NorthRouterBillingAdapter(db)
            )
        assert registration.created
        return str(registration.identity.active_organization_id)


async def test_grant_commits_with_the_signup(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lot commits in the signup's transaction; a losing race for the address adds nothing."""
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "2.00")
    configure_from_environment()
    org_id = await _signup(session_factory, "ada@example.com")

    async with session_factory() as db:
        lot = await db.scalar(select(NrCreditLot))
        assert lot is not None
        assert (lot.scope, lot.amount) == ("free_tier", _money(Decimal("2.00")))
        assert lot.source_ref == f"signup:{org_id}"

    # A second signup for the address loses the race and founds nothing, so it funds nothing.
    async with session_factory() as db:
        uow = UnitOfWork(db)
        async with uow:
            again = await _service(db, uow).provision_signup_tenancy(
                email="ada@example.com", full_name="Ada", billing=NorthRouterBillingAdapter(db)
            )
        assert not again.created
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(NrCreditLot)) == 1
        assert await db.scalar(select(func.count()).select_from(Organization)) == 1


async def test_grant_failure_rolls_back_the_signup(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No account without its credit: a failing grant takes the whole signup down."""
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "2.00")
    configure_from_environment()
    import northrouter_billing.grants as grants

    async def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("grant failed")

    monkeypatch.setattr(grants, "apply_grant", boom)
    async with session_factory() as db:
        uow = UnitOfWork(db)
        with pytest.raises(RuntimeError, match="grant failed"):
            async with uow:
                await _service(db, uow).provision_signup_tenancy(
                    email="bob@example.com", full_name="Bob", billing=NorthRouterBillingAdapter(db)
                )
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 0
        assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0


async def test_failure_after_the_grant_rolls_the_grant_back(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No credit without its account: a later failure in the same unit of work undoes the grant."""
    monkeypatch.setenv("NORTHROUTER_SIGNUP_GRANT_CREDITS", "2.00")
    configure_from_environment()
    async with session_factory() as db:
        uow = UnitOfWork(db)
        with pytest.raises(ValueError):
            async with uow:
                await _service(db, uow).provision_signup_tenancy(
                    email="cy@example.com", full_name="Cy", billing=NorthRouterBillingAdapter(db)
                )
                raise ValueError("a later signup step failed")
    async with session_factory() as db:
        assert await db.scalar(select(func.count()).select_from(User)) == 0
        assert await db.scalar(select(func.count()).select_from(NrCreditLot)) == 0
        assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0
