"""nr_0010 stamps pre-CAD consume rows as USD source at rate 1; ``/me/spend`` adds ``estimated_cad``.

The stamp keeps ``credits`` what the balance actually paid, and the estimate answers
the other question — what the same spending would cost at today's rate — without the
two numbers ever being confused for each other. ``nr_0011`` then re-meters the stamped
rows at the newest stored rate, after which the two numbers tell the same story.
"""

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conftest import configure_from_environment, seed_tenancy_org
from gateway.api.deps import get_config, get_db
from gateway.container import build_container
from gateway.core.config import GatewayConfig
from gateway.exceptions import TenancyError
from gateway.models.tenancy import DashboardSession
from gateway.models.tenancy import User as TenancyUser
from gateway.ports.billing_port import NO_TOOLS, BilledModel
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from northrouter_billing.adapter import NorthRouterBillingAdapter
from northrouter_billing.credit_routes import credit_router
from northrouter_billing.fx import record_rate
from northrouter_billing.models import NrLedgerEntry, NrOrg
from northrouter_billing.routes import GrantRequest, billing_router, grant_funds
from northrouter_billing.settings import current_settings

MASTER_KEY = "master-secret-token"
USD_CAD = Decimal("1.3712")


def _stamp_module() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "northrouter_billing"
        / "alembic"
        / "versions"
        / "nr_0010_legacy_usd_source.py"
    )
    spec = importlib.util.spec_from_file_location("nr_0010_legacy_usd_source", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def usd_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Price calls in USD, as production does."""
    monkeypatch.setenv("NORTHROUTER_PRICE_CURRENCY_DEFAULT", "USD")
    monkeypatch.setenv("NORTHROUTER_TOOL_PRICE_CURRENCY", "USD")
    configure_from_environment()


async def _store_rate(
    db: AsyncSession, rate: Decimal = USD_CAD, *, at: datetime | None = None, margin: Decimal = Decimal("0")
) -> None:
    await record_rate(
        db,
        from_currency="USD",
        base_rate=rate,
        reference_rate=None,
        reference_provider=None,
        source="stripe",
        source_ref="fxq_test",
        margin_percent=margin,
        now=at or datetime.now(UTC),
    )
    await db.commit()


async def _stamp(db: AsyncSession) -> int:
    module = _stamp_module()

    def run(session: Any) -> int:
        return module.stamp_legacy_usd_source(session.connection())

    return await db.run_sync(run)


async def _unstamp(db: AsyncSession) -> int:
    module = _stamp_module()

    def run(session: Any) -> int:
        return module.unstamp_legacy_usd_source(session.connection())

    return await db.run_sync(run)


def _remeter_module() -> Any:
    path = (
        Path(__file__).resolve().parents[1]
        / "northrouter_billing"
        / "alembic"
        / "versions"
        / "nr_0011_remeter_legacy_usd.py"
    )
    spec = importlib.util.spec_from_file_location("nr_0011_remeter_legacy_usd", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _remeter(db: AsyncSession) -> tuple[Decimal | None, int, dict[Any, Decimal]]:
    module = _remeter_module()

    def run(session: Any) -> tuple[Decimal | None, int, dict[Any, Decimal]]:
        return module.remeter_legacy_usd(session.connection())

    return await db.run_sync(run)


async def _unremeter(db: AsyncSession) -> int:
    module = _remeter_module()

    def run(session: Any) -> int:
        return module.unremeter_legacy_usd(session.connection())

    return await db.run_sync(run)


def _legacy_entry(
    org_id: uuid.UUID, amount: str, *, scope: str = "general", created_at: datetime | None = None
) -> NrLedgerEntry:
    """A consume row in the shape pre-CAD history has: USD-unit amount, no source columns."""
    return NrLedgerEntry(
        org_id=org_id,
        type="consume",
        amount=Decimal(amount),
        ref=f"legacy:{uuid.uuid4()}",
        scope=scope,
        created_at=created_at or datetime.now(UTC),
    )


def _fx_audit_entry(org_id: uuid.UUID, amount: str, *, model: str | None = None) -> NrLedgerEntry:
    """A NULL-source consume row whose metadata carries an fx audit: a stamping failure, not history."""
    return NrLedgerEntry(
        org_id=org_id,
        type="consume",
        amount=Decimal(amount),
        ref=f"fxrow:{uuid.uuid4()}",
        metadata_json='{"fx":{"model":{"source_currency":"USD"}}}',
        model=model,
        created_at=datetime.now(UTC),
    )


async def _org_with_owner(db: AsyncSession) -> tuple[NrOrg, TenancyUser]:
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    await grant_funds(
        org_id,
        GrantRequest(amount="100", idempotency_key="seed", reason="Seed"),
        db,
        "service",
        current_settings(),
    )
    return await NorthRouterBillingAdapter(db).ensure_org(org_id), owner


def _app(db: AsyncSession) -> FastAPI:
    app = FastAPI()
    app.state.container = build_container("northrouter_billing.overlay:register")
    app.include_router(billing_router, prefix="/api/v1")
    app.include_router(credit_router, prefix="/api/v1")

    @app.exception_handler(TenancyError)
    async def _handle_tenancy_error(_request: Any, exc: TenancyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    async def _override_db() -> Any:
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_config] = lambda: GatewayConfig(master_key=MASTER_KEY)
    return app


async def _signed_in(db: AsyncSession, user: TenancyUser) -> httpx.AsyncClient:
    token = f"session-{uuid.uuid4().hex}"
    db.add(
        DashboardSession(
            user_id=user.id, token_hash=hash_session_token(token), expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
    )
    await db.commit()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(db)), base_url="http://test")
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client


@pytest.mark.asyncio
async def test_stamp_records_usd_source_once_and_leaves_the_rest(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.000000"))
    db.add(org)
    await db.flush()

    legacy = _legacy_entry(org.id, "0.760000")
    rate_id = uuid.uuid4()
    converted = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.371200"),
        ref="live:usd",
        source_currency="USD",
        source_amount=Decimal("1.000000"),
        fx_rate=USD_CAD,
        fx_rate_id=rate_id,
    )
    native = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.000000"),
        ref="live:cad",
        source_currency="CAD",
        source_amount=Decimal("1.000000"),
        fx_rate=Decimal("1"),
    )
    purchase = NrLedgerEntry(org_id=org.id, type="grant", amount=Decimal("50.000000"), ref="buy:x")
    db.add_all([legacy, converted, native, purchase])
    await db.commit()

    assert await _stamp(db) == 1
    rows = {
        row.ref: row
        for row in await db.scalars(
            select(NrLedgerEntry).execution_options(populate_existing=True).order_by(NrLedgerEntry.ref)
        )
    }
    legacy = rows[legacy.ref]
    assert (legacy.source_currency, legacy.source_amount, legacy.fx_rate, legacy.fx_rate_id) == (
        "USD",
        Decimal("0.760000"),
        Decimal("1"),
        None,
    )
    assert legacy.amount == Decimal("0.760000")  # the debit itself is untouched
    converted = rows["live:usd"]
    assert (converted.source_currency, converted.fx_rate, converted.fx_rate_id) == ("USD", USD_CAD, rate_id)
    assert rows["live:cad"].source_currency == "CAD"
    assert rows["buy:x"].source_currency is None  # only consume rows describe a source
    assert await _stamp(db) == 0  # idempotent


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_reports_stamped_legacy_spend_with_a_today_estimate(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000"))
    db.add(_legacy_entry(org.id, "5.000000", created_at=datetime.now(UTC) - timedelta(days=40)))
    await db.commit()
    assert await _stamp(db) == 2

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    # The window holds one US$0.76 debit: credits stay what the balance paid, the
    # estimate restates it at today's rate, and the out-of-window row appears nowhere.
    assert spend["total"] == {
        "credits": "0.760000",
        "free_credits": "0.000000",
        "estimated_cad": "1.042112",
    }
    [group] = spend["data"]
    assert group["key"] is None and group["credits"] == "0.760000"
    assert group["estimated_cad"] == "1.042112"
    # Rate 1 is honest: the debit really was 1 credit per dollar; the estimate is the restatement.
    assert group["source"] == [{"currency": "USD", "amount": "0.760000", "average_rate": "1.0000"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_blends_stamped_legacy_and_converted_spend_in_one_group(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    # A legacy row carrying attribution is the shape nr_0009 leaves behind.
    stamped_legacy = _legacy_entry(org.id, "0.760000")
    stamped_legacy.model = "gpt-x"
    db.add(stamped_legacy)
    await db.commit()
    await _stamp(db)
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org.otari_org_id,
        amount=Decimal("1.00"),
        billed=BilledModel(provider="openai", model="gpt-x", open_weights=False),
        tools=NO_TOOLS,
        idempotency_key="post-cad",
    )
    await db.commit()

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    [group] = spend["data"]
    assert group["key"] == "gpt-x"
    assert group["credits"] == "2.131200"  # 0.76 paid at rate 1 + 1.00 converted at 1.3712
    assert group["estimated_cad"] == "2.413312"  # US$1.76 at today's rate
    # The blended average_rate is now honest: it is the rate actually applied, per dollar of source.
    assert group["source"] == [{"currency": "USD", "amount": "1.760000", "average_rate": "1.2109"}]
    assert spend["total"]["estimated_cad"] == "2.413312"


@pytest.mark.asyncio
async def test_spend_estimate_is_null_when_a_source_currency_has_no_rate(db: AsyncSession) -> None:
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    # No USD rate has ever been stored: credits stay reported, the estimate refuses to guess.
    assert spend["total"] == {"credits": "0.760000", "free_credits": "0.000000", "estimated_cad": None}
    [group] = spend["data"]
    assert group["credits"] == "0.760000" and group["estimated_cad"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_estimate_uses_the_newest_rate(db: AsyncSession) -> None:
    await _store_rate(db, Decimal("1.20"), at=datetime.now(UTC) - timedelta(days=1))
    await _store_rate(db, Decimal("1.40"))
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    assert spend["total"]["estimated_cad"] == "1.064000"  # 0.76 at 1.40, not at 1.20


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_estimate_covers_free_credit_spend(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000", scope="starter"))
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    [group] = spend["data"]
    assert group["credits"] == "0.000000" and group["free_credits"] == "0.760000"
    # The estimate covers paid and free spend together, mirroring source.
    assert group["estimated_cad"] == "1.042112"


@pytest.mark.asyncio
async def test_spend_of_an_org_without_history_reports_a_zero_estimate(db: AsyncSession) -> None:
    _org, owner = await _org_with_owner(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    assert spend["total"] == {"credits": "0.000000", "free_credits": "0.000000", "estimated_cad": "0.000000"}
    assert spend["data"] == []


@pytest.mark.asyncio
async def test_stamp_skips_null_source_rows_that_carry_an_fx_audit(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.000000"))
    db.add(org)
    await db.flush()
    legacy = _legacy_entry(org.id, "0.760000")
    legacy.metadata_json = '{"lot_id":"lot-1"}'  # real pre-CAD metadata: non-NULL, no fx audit
    failed_stamp = _fx_audit_entry(org.id, "1.000000")
    db.add_all([legacy, failed_stamp])
    await db.commit()

    assert await _stamp(db) == 1  # the fx-audit row is a mixed-currency row or stamping failure, not history
    rows = {
        row.ref: row
        for row in await db.scalars(
            select(NrLedgerEntry).execution_options(populate_existing=True).order_by(NrLedgerEntry.ref)
        )
    }
    assert rows[legacy.ref].source_currency == "USD"
    assert rows[failed_stamp.ref].source_currency is None


@pytest.mark.asyncio
async def test_unstamp_reverts_stamped_rows_and_leaves_live_rows(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.000000"))
    db.add(org)
    await db.flush()
    legacy = _legacy_entry(org.id, "0.760000")
    live_usd = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.371200"),
        ref="live:usd",
        source_currency="USD",
        source_amount=Decimal("1.000000"),
        fx_rate=USD_CAD,
        fx_rate_id=uuid.uuid4(),
    )
    live_cad = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.000000"),
        ref="live:cad",
        source_currency="CAD",
        source_amount=Decimal("1.000000"),
        fx_rate=Decimal("1"),
    )
    db.add_all([legacy, live_usd, live_cad])
    await db.commit()
    assert await _stamp(db) == 1

    assert await _unstamp(db) == 1
    rows = {
        row.ref: row
        for row in await db.scalars(
            select(NrLedgerEntry).execution_options(populate_existing=True).order_by(NrLedgerEntry.ref)
        )
    }
    assert (rows[legacy.ref].source_currency, rows[legacy.ref].source_amount, rows[legacy.ref].fx_rate) == (
        None,
        None,
        None,
    )
    assert rows["live:usd"].source_currency == "USD" and rows["live:usd"].fx_rate == USD_CAD
    assert rows["live:cad"].source_currency == "CAD"


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_estimate_is_null_for_a_group_with_sourceless_credits(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    stamped_legacy = _legacy_entry(org.id, "0.760000")
    stamped_legacy.model = "gpt-a"
    orphan = _fx_audit_entry(org.id, "1.000000", model="gpt-b")
    db.add_all([stamped_legacy, orphan])
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    # gpt-b holds credits no source explains: it says null rather than undercounting,
    # and the total follows; gpt-a keeps its own estimate.
    assert spend["total"]["credits"] == "1.760000" and spend["total"]["estimated_cad"] is None
    by_key = {row["key"]: row for row in spend["data"]}
    assert by_key["gpt-a"]["estimated_cad"] == "1.042112"
    assert by_key["gpt-b"]["credits"] == "1.000000" and by_key["gpt-b"]["estimated_cad"] is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_estimate_applies_the_margin(db: AsyncSession) -> None:
    await _store_rate(db, margin=Decimal("1"))  # applied rate 1.3712 * 1.01 = 1.384912
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    assert spend["total"]["estimated_cad"] == "1.052533"  # 0.76 at the margin-inclusive rate


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_estimate_adds_cad_source_at_face_value(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    legacy = _legacy_entry(org.id, "0.760000")
    legacy.model = "gpt-a"
    native = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.000000"),
        ref="live:cad",
        model="gpt-a",
        source_currency="CAD",
        source_amount=Decimal("1.000000"),
        fx_rate=Decimal("1"),
    )
    db.add_all([legacy, native])
    await db.commit()
    await _stamp(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    [group] = spend["data"]
    assert group["credits"] == "1.760000"
    # US$0.76 at today's rate plus C$1.00 at face value.
    assert group["estimated_cad"] == "2.042112"


@pytest.mark.asyncio
async def test_remeter_restates_stamped_amounts_at_the_newest_rate_and_leaves_the_rest(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    legacy = _legacy_entry(org.id, "0.760000")
    rate_id = uuid.uuid4()
    # A genuine post-cutover charge names its rate row, even at a rate of 1.
    converted = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.000000"),
        ref="live:usd",
        source_currency="USD",
        source_amount=Decimal("1.000000"),
        fx_rate=Decimal("1"),
        fx_rate_id=rate_id,
    )
    native = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("2.000000"),
        ref="live:cad",
        source_currency="CAD",
        source_amount=Decimal("2.000000"),
        fx_rate=Decimal("1"),
    )
    db.add_all([legacy, converted, native])
    await db.commit()
    await _store_rate(db)
    assert await _stamp(db) == 1

    rate, remetered, deltas = await _remeter(db)
    assert (rate, remetered) == (USD_CAD, 1)
    assert sum(deltas.values()) == Decimal("0.282112")  # 1.042112 - 0.76

    rows = {
        row.ref: row
        for row in await db.scalars(
            select(NrLedgerEntry).execution_options(populate_existing=True).order_by(NrLedgerEntry.ref)
        )
    }
    remetered_row = rows[legacy.ref]
    assert remetered_row.amount == Decimal("1.042112")  # US$0.76 at 1.3712, now in credits
    assert remetered_row.fx_rate == USD_CAD  # the row records the rate applied
    assert remetered_row.fx_rate_id is None  # still the downgrade signature
    assert (remetered_row.source_currency, remetered_row.source_amount) == ("USD", Decimal("0.760000"))
    # The genuine post-cutover charge and the CAD-native row are not stamps; neither moved.
    assert (rows["live:usd"].amount, rows["live:usd"].fx_rate_id) == (Decimal("1.000000"), rate_id)
    assert (rows["live:cad"].amount, rows["live:cad"].fx_rate) == (Decimal("2.000000"), Decimal("1"))

    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("49.717888")  # 50 - the delta, to the last place


@pytest.mark.asyncio
async def test_remeter_fails_closed_when_no_rate_is_stored(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    assert await _stamp(db) == 1

    # Rows that need re-metering and no stored rate: refuse rather than guess one.
    with pytest.raises(RuntimeError, match="no USD->CAD exchange rate"):
        await _remeter(db)


@pytest.mark.asyncio
async def test_remeter_without_stamped_rows_needs_no_rate(db: AsyncSession) -> None:
    # The migration chain runs on a fresh database; an empty ledger has nothing to re-meter.
    assert await _remeter(db) == (None, 0, {})


@pytest.mark.asyncio
async def test_remeter_allows_a_balance_to_end_negative(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("0.100000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _store_rate(db)
    await _stamp(db)

    await _remeter(db)

    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    # 0.10 - 0.282112. Uniform accounting is the product decision: the shortfall shows.
    assert balance.balance == Decimal("-0.182112")


@pytest.mark.asyncio
async def test_unremeter_restores_amounts_and_balances_exactly(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    db.add(_legacy_entry(org.id, "5.000000"))
    await db.commit()
    await _store_rate(db)
    await _stamp(db)
    await _remeter(db)

    assert await _unremeter(db) == 2
    rows = {
        row.ref: row
        for row in await db.scalars(
            select(NrLedgerEntry).execution_options(populate_existing=True).order_by(NrLedgerEntry.ref)
        )
    }
    for row in rows.values():
        # Back to the nr_0010 stamp: the debit is the USD figure again, at rate 1.
        assert row.amount == row.source_amount
        assert (row.source_currency, row.fx_rate, row.fx_rate_id) == ("USD", Decimal("1"), None)
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.000000")  # both deltas given back, to the last place


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_spend_credits_and_the_estimate_agree_once_legacy_rows_are_re_metered(db: AsyncSession) -> None:
    await _store_rate(db)
    org, owner = await _org_with_owner(db)
    db.add(_legacy_entry(org.id, "0.760000"))
    db.add(_legacy_entry(org.id, "5.000000", created_at=datetime.now(UTC) - timedelta(days=40)))
    await db.commit()
    await _stamp(db)
    await _remeter(db)

    async with await _signed_in(db, owner) as client:
        spend = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()

    # The ledger now says one thing twice: the debit is the USD figure at today's
    # rate, so credits and estimated_cad agree to the cent.
    assert spend["total"]["credits"] == "1.042112"
    assert spend["total"]["estimated_cad"] == "1.042112"


@pytest.mark.asyncio
async def test_remeter_leaves_scoped_rows_stamped_and_out_of_the_balance(db: AsyncSession) -> None:
    """Free-tier draws and absorbed rows never moved the paid balance; re-metering them would."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    general = _legacy_entry(org.id, "1.000000")
    draw = _legacy_entry(org.id, "2.000000", scope="free_tier")
    absorbed = _legacy_entry(org.id, "3.000000", scope="free_tier")
    db.add_all([general, draw, absorbed])
    await db.commit()
    await _store_rate(db)
    assert await _stamp(db) == 3

    rate, remetered, deltas = await _remeter(db)
    assert (rate, remetered) == (USD_CAD, 1)
    assert deltas == {org.id: Decimal("0.371200")}  # only the general row: 1.3712 - 1.00

    rows = {row.ref: row for row in await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))}
    assert rows[general.ref].amount == Decimal("1.371200")
    for scoped in (draw, absorbed):
        row = rows[scoped.ref]
        # The scoped rows keep the rate-1 stamp: lot reconciliation stays intact.
        assert (row.amount, row.source_amount, row.fx_rate) == (
            row.source_amount,
            row.source_amount,
            Decimal("1"),
        )
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("49.628800")


@pytest.mark.asyncio
async def test_remeter_rounds_half_up_where_sql_would_tie(db: AsyncSession) -> None:
    """SQLite stores Numeric as float; the Python-computed amount must win on exact ties."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("100.000000"))
    db.add(org)
    await db.flush()
    tie_low = _legacy_entry(org.id, "0.000007")
    tie_high = _legacy_entry(org.id, "1.000001")
    db.add_all([tie_low, tie_high])
    await db.commit()
    await _store_rate(db, Decimal("1.5"))
    await _stamp(db)

    rate, remetered, deltas = await _remeter(db)
    assert (rate, remetered) == (Decimal("1.5"), 2)
    rows = {row.ref: row for row in await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))}
    assert rows[tie_low.ref].amount == Decimal("0.000011")  # 0.0000105 half-up, not the float-rounded 0.000010
    assert rows[tie_high.ref].amount == Decimal("1.500002")  # 1.5000015 half-up, not the float-rounded 1.500001
    assert deltas[org.id] == Decimal("0.500005")  # the stored changes, summed: 0.000004 + 0.500001
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("99.499995")


@pytest.mark.asyncio
async def test_unremeter_reverses_after_a_newer_rate_arrives(db: AsyncSession) -> None:
    """The FX cron stores a new rate hourly; the downgrade reads each row's own figures."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _store_rate(db)
    await _stamp(db)
    await _remeter(db)
    await _store_rate(db, Decimal("1.4000"))

    assert await _unremeter(db) == 1
    row = (await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))).one()
    assert (row.amount, row.source_amount, row.fx_rate, row.fx_rate_id) == (
        Decimal("0.760000"),
        Decimal("0.760000"),
        Decimal("1"),
        None,
    )
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.000000")


@pytest.mark.asyncio
async def test_unremeter_refuses_candidates_with_mixed_rates(db: AsyncSession) -> None:
    """More than one fx_rate under the signature means something else wrote these rows."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add_all(
        [
            NrLedgerEntry(
                org_id=org.id,
                type="consume",
                amount=Decimal("1.371200"),
                ref="hand:one",
                source_currency="USD",
                source_amount=Decimal("1.000000"),
                fx_rate=USD_CAD,
            ),
            NrLedgerEntry(
                org_id=org.id,
                type="consume",
                amount=Decimal("1.400000"),
                ref="hand:two",
                source_currency="USD",
                source_amount=Decimal("1.000000"),
                fx_rate=Decimal("1.4"),
            ),
        ]
    )
    await db.commit()

    with pytest.raises(RuntimeError, match="distinct fx_rates"):
        await _unremeter(db)


@pytest.mark.asyncio
async def test_remeter_keeps_org_deltas_separate(db: AsyncSession) -> None:
    first = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    second = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add_all([first, second])
    await db.flush()
    db.add(_legacy_entry(first.id, "1.000000"))
    db.add(_legacy_entry(second.id, "2.000000"))
    await db.commit()
    await _store_rate(db)
    await _stamp(db)

    _, remetered, deltas = await _remeter(db)
    assert remetered == 2
    assert deltas == {first.id: Decimal("0.371200"), second.id: Decimal("0.742400")}
    balances = {
        org.id: org.balance for org in await db.scalars(select(NrOrg).execution_options(populate_existing=True))
    }
    assert balances[first.id] == Decimal("49.628800")
    assert balances[second.id] == Decimal("49.257600")


@pytest.mark.asyncio
async def test_remeter_handles_a_zero_amount_row(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.000000"))
    await db.commit()
    await _store_rate(db)
    await _stamp(db)

    rate, remetered, deltas = await _remeter(db)
    assert (rate, remetered) == (USD_CAD, 1)
    assert deltas[org.id] == Decimal("0.000000")
    row = (await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))).one()
    assert (row.amount, row.fx_rate) == (Decimal("0.000000"), USD_CAD)
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.000000")


@pytest.mark.asyncio
async def test_remeter_leaves_fx_audit_skipped_rows_alone(db: AsyncSession) -> None:
    """The rows nr_0010 skipped (NULL source with an fx audit) are not re-metering material either."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    skipped = _fx_audit_entry(org.id, "0.500000", model="some/model")
    db.add(skipped)
    await db.commit()
    await _store_rate(db)
    assert await _stamp(db) == 0

    assert await _remeter(db) == (None, 0, {})
    row = (await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))).one()
    assert (row.source_currency, row.source_amount, row.fx_rate) == (None, None, None)


@pytest.mark.asyncio
async def test_remeter_fails_closed_when_only_a_non_usd_rate_is_stored(db: AsyncSession) -> None:
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await record_rate(
        db,
        from_currency="EUR",
        base_rate=Decimal("1.2000"),
        reference_rate=None,
        reference_provider=None,
        source="stripe",
        source_ref="fxq_eur",
        margin_percent=Decimal("0"),
        now=datetime.now(UTC),
    )
    await db.commit()
    await _stamp(db)

    with pytest.raises(RuntimeError, match="no USD->CAD exchange rate"):
        await _remeter(db)


@pytest.mark.asyncio
async def test_full_reversal_chain_returns_rows_to_unstamped(db: AsyncSession) -> None:
    """nr_0011 downgrade then nr_0010 unstamp: the rows end exactly as history left them."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    db.add(_legacy_entry(org.id, "0.760000"))
    await db.commit()
    await _store_rate(db)
    assert await _stamp(db) == 1
    await _remeter(db)
    assert await _unremeter(db) == 1
    assert await _unstamp(db) == 1

    row = (await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))).one()
    assert (row.source_currency, row.source_amount, row.fx_rate, row.fx_rate_id) == (None, None, None, None)
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.000000")


@pytest.mark.asyncio
async def test_unremeter_leaves_scoped_rows_alone(db: AsyncSession) -> None:
    """The downgrade's scope filter matters as much as the upgrade's: scoped rows were never on the balance."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    scoped = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        scope="free_tier",
        amount=Decimal("1.371200"),
        ref="scoped:draw",
        source_currency="USD",
        source_amount=Decimal("1.000000"),
        fx_rate=USD_CAD,
    )
    general = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.371200"),
        ref="general:stamp",
        source_currency="USD",
        source_amount=Decimal("1.000000"),
        fx_rate=USD_CAD,
    )
    db.add_all([scoped, general])
    await db.commit()

    assert await _unremeter(db) == 1  # only the general row reverses
    rows = {row.ref: row for row in await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))}
    assert (rows["scoped:draw"].amount, rows["scoped:draw"].fx_rate) == (Decimal("1.371200"), USD_CAD)
    assert (rows["general:stamp"].amount, rows["general:stamp"].fx_rate) == (Decimal("1.000000"), Decimal("1"))
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.371200")  # only the general delta came back


@pytest.mark.asyncio
async def test_remeter_leaves_rows_whose_source_differs_from_amount(db: AsyncSession) -> None:
    """A hand-stamped row with source_amount != amount is not a clean stamp; leave it for a human."""
    org = NrOrg(otari_org_id=uuid.uuid4(), balance=Decimal("50.000000"))
    db.add(org)
    await db.flush()
    hand = NrLedgerEntry(
        org_id=org.id,
        type="consume",
        amount=Decimal("1.000000"),
        ref="hand:mismatch",
        source_currency="USD",
        source_amount=Decimal("2.000000"),
        fx_rate=Decimal("1"),
    )
    db.add(hand)
    await db.commit()
    await _store_rate(db)

    assert await _remeter(db) == (None, 0, {})
    row = (await db.scalars(select(NrLedgerEntry).execution_options(populate_existing=True))).one()
    assert (row.amount, row.source_amount, row.fx_rate) == (Decimal("1.000000"), Decimal("2.000000"), Decimal("1"))
    balance = await db.scalar(select(NrOrg).execution_options(populate_existing=True).where(NrOrg.id == org.id))
    assert balance is not None
    assert balance.balance == Decimal("50.000000")
