"""CAD credits: exchange rates from Stripe, conversion at hold and charge, and the credit read routes."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import northrouter_billing.fx_source as fx_source
from conftest import SERVICE_TOKEN, configure_from_environment, seed_tenancy_org
from gateway.api.deps import get_config, get_db
from gateway.container import build_container
from gateway.core.config import GatewayConfig
from gateway.exceptions import TenancyError
from gateway.models.tenancy import DashboardSession, Organization
from gateway.models.tenancy import User as TenancyUser
from gateway.ports.billing_port import NO_TOOLS, BilledModel, ToolUse
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from northrouter_billing.adapter import NorthRouterBillingAdapter, post_ledger
from northrouter_billing.credit_routes import credit_router
from northrouter_billing.fx import (
    RATE_ROW_INTERVAL,
    FxRateUnavailableError,
    applied_rate,
    convert,
    is_stale,
    latest_rate,
    record_rate,
)
from northrouter_billing.models import NrCreditLot, NrFxRate, NrHold, NrLedgerEntry, NrModelRule, NrOrg, NrPriceCurrency
from northrouter_billing.routes import GrantRequest, billing_router, grant_funds
from northrouter_billing.settings import current_settings, load_settings

MASTER_KEY = "master-secret-token"
SERVICE = {"Authorization": f"Bearer {SERVICE_TOKEN}"}
USD_CAD = Decimal("1.3712")
TOKEN = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}

# The shape Stripe documents for an fx_quote (2026-11-18.preview), trimmed to what the overlay reads.
STRIPE_QUOTE = {
    "id": "fxq_1Test",
    "object": "fx_quote",
    "created": 1765100000,
    "livemode": False,
    "lock_duration": "none",
    "lock_expires_at": None,
    "lock_status": "none",
    "to_currency": "cad",
    "rates": {
        "usd": {
            "exchange_rate": 1.3575,
            "rate_details": {
                "base_rate": 1.3712,
                "fx_fee_rate": 0.01,
                "reference_rate": 1.37094,
                "reference_rate_provider": "ecb",
            },
        }
    },
    "usage": {"type": "payment"},
}


@pytest.fixture
def usd_pricing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Price calls and tools in USD, as production does."""
    monkeypatch.setenv("NORTHROUTER_PRICE_CURRENCY_DEFAULT", "USD")
    monkeypatch.setenv("NORTHROUTER_TOOL_PRICE_CURRENCY", "USD")
    configure_from_environment()


async def _store_rate(db: AsyncSession, rate: Decimal = USD_CAD, *, at: datetime | None = None) -> NrFxRate:
    row, _written = await record_rate(
        db,
        from_currency="USD",
        base_rate=rate,
        reference_rate=None,
        reference_provider=None,
        source="stripe",
        source_ref="fxq_test",
        margin_percent=Decimal("0"),
        now=at or datetime.now(UTC),
    )
    await db.commit()
    return row


async def _funded_org(db: AsyncSession, credits: str = "100") -> tuple[uuid.UUID, NrOrg]:
    org_id = uuid.uuid4()
    db.add(Organization(id=org_id, name=f"Org {org_id.hex[:8]}", slug=f"org-{org_id.hex[:12]}"))
    await db.flush()
    org = await NorthRouterBillingAdapter(db).ensure_org(org_id)
    await post_ledger(db, org_id=org.id, entry_type="grant", amount=Decimal(credits), ref=f"seed:{uuid.uuid4()}")
    await db.commit()
    return org_id, org


async def _consume_rows(db: AsyncSession, org: NrOrg) -> list[NrLedgerEntry]:
    rows = await db.scalars(
        select(NrLedgerEntry)
        .where(NrLedgerEntry.org_id == org.id, NrLedgerEntry.type == "consume")
        .order_by(NrLedgerEntry.amount)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def _balance(db: AsyncSession, org: NrOrg) -> Decimal:
    await db.refresh(org)
    return Decimal(org.balance)


# Settings


def test_settings_read_credit_names_and_still_accept_the_usd_spellings() -> None:
    legacy = load_settings({**TOKEN, "NORTHROUTER_MIN_AVAILABLE_USD": "2", "NORTHROUTER_MAX_GRANT_USD": "50"})
    assert (legacy.min_available, legacy.max_grant) == (Decimal("2.000000"), Decimal("50.000000"))
    both = load_settings({**TOKEN, "NORTHROUTER_MIN_AVAILABLE": "3", "NORTHROUTER_MIN_AVAILABLE_USD": "2"})
    assert both.min_available == Decimal("3.000000")
    with pytest.raises(ValueError, match="NORTHROUTER_MIN_AVAILABLE_USD"):
        load_settings({**TOKEN, "NORTHROUTER_MIN_AVAILABLE_USD": "-1"})
    with pytest.raises(ValueError, match="^NORTHROUTER_MIN_AVAILABLE must"):
        load_settings({**TOKEN, "NORTHROUTER_MIN_AVAILABLE": "-1"})


def test_settings_default_to_usd_prices_and_the_agreed_purchase_options() -> None:
    settings = load_settings(TOKEN)
    assert (settings.price_currency_default, settings.tool_price_currency) == ("USD", "USD")
    assert settings.purchase_presets == (Decimal("10.000000"), Decimal("25.000000"), Decimal("100.000000"))
    assert (settings.purchase_min, settings.purchase_max) == (Decimal("5.000000"), Decimal("500.000000"))
    assert settings.fx_margin_percent == Decimal("0") and settings.fx_max_age_minutes == 90
    assert settings.stripe_secret_key is None and settings.billing_url is None


@pytest.mark.parametrize(
    ("environment", "name"),
    [
        ({"NORTHROUTER_PRICE_CURRENCY_DEFAULT": "dollars"}, "NORTHROUTER_PRICE_CURRENCY_DEFAULT"),
        ({"NORTHROUTER_TOOL_PRICE_CURRENCY": "US"}, "NORTHROUTER_TOOL_PRICE_CURRENCY"),
        ({"NORTHROUTER_FX_MARGIN_PERCENT": "-1"}, "NORTHROUTER_FX_MARGIN_PERCENT"),
        ({"NORTHROUTER_FX_MARGIN_PERCENT": "11"}, "NORTHROUTER_FX_MARGIN_PERCENT"),
        ({"NORTHROUTER_FX_MAX_AGE_MINUTES": "0"}, "NORTHROUTER_FX_MAX_AGE_MINUTES"),
        ({"NORTHROUTER_STRIPE_SECRET_KEY": "pk_test_123"}, "NORTHROUTER_STRIPE_SECRET_KEY"),
        ({"NORTHROUTER_BILLING_URL": "http://example.com/billing"}, "NORTHROUTER_BILLING_URL"),
        ({"NORTHROUTER_STRIPE_MIN_PURCHASE_CAD": "0.25"}, "NORTHROUTER_STRIPE_MIN_PURCHASE_CAD"),
        ({"NORTHROUTER_STRIPE_MAX_PURCHASE_CAD": "4"}, "NORTHROUTER_STRIPE_MAX_PURCHASE_CAD"),
        ({"NORTHROUTER_STRIPE_PRESETS_CAD": "10,1000"}, "NORTHROUTER_STRIPE_PRESETS_CAD"),
        ({"NORTHROUTER_STRIPE_PRESETS_CAD": "ten"}, "NORTHROUTER_STRIPE_PRESETS_CAD"),
    ],
)
def test_settings_refuse_malformed_credit_settings(environment: dict[str, str], name: str) -> None:
    with pytest.raises(ValueError, match=name):
        load_settings({**TOKEN, **environment})


def test_settings_never_render_the_stripe_key() -> None:
    settings = load_settings({**TOKEN, "NORTHROUTER_STRIPE_SECRET_KEY": "rk_test_supersecretvalue"})
    assert "supersecret" not in repr(settings)
    assert "stripe_secret_key=<hidden>" in repr(settings)


# The Stripe FX Quotes source


def test_a_stripe_quote_parses_to_exact_decimals() -> None:
    body = json.loads(json.dumps(STRIPE_QUOTE), parse_float=Decimal)
    [quote] = fx_source.parse_quote(body, to_currency="CAD", from_currencies=["USD"])
    assert quote.from_currency == "USD" and quote.to_currency == "CAD"
    assert quote.base_rate == Decimal("1.3712")
    assert quote.exchange_rate == Decimal("1.3575")
    assert quote.reference_rate == Decimal("1.37094")
    assert (quote.reference_provider, quote.quote_id) == ("ecb", "fxq_1Test")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body.update(object="exchange_rate"),
        lambda body: body.update(to_currency="usd"),
        lambda body: body.update(rates={}),
        lambda body: body["rates"]["usd"].pop("rate_details"),
        lambda body: body["rates"]["usd"]["rate_details"].update(base_rate=0),
        lambda body: body["rates"]["usd"]["rate_details"].update(base_rate="NaN"),
    ],
)
def test_an_unusable_stripe_quote_is_refused(mutate: Any) -> None:
    body = json.loads(json.dumps(STRIPE_QUOTE), parse_float=Decimal)
    mutate(body)
    with pytest.raises(fx_source.FxSourceError):
        fx_source.parse_quote(body, to_currency="CAD", from_currencies=["USD"])


@pytest.mark.asyncio
async def test_the_stripe_request_asks_for_an_unlocked_quote_under_the_pinned_version() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=STRIPE_QUOTE)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        quotes = await fx_source.fetch_stripe_rates(
            secret_key="rk_test_key",
            api_version="2026-11-18.preview",
            to_currency="CAD",
            from_currencies=["usd"],
            client=client,
        )
    assert [quote.base_rate for quote in quotes] == [Decimal("1.3712")]
    [request] = seen
    assert str(request.url) == fx_source.STRIPE_FX_QUOTES_URL
    assert request.headers["Authorization"] == "Bearer rk_test_key"
    assert request.headers["Stripe-Version"] == "2026-11-18.preview"
    form = httpx.QueryParams(request.content.decode())
    assert (form["to_currency"], form["lock_duration"], form.get_list("from_currencies[]")) == ("cad", "none", ["usd"])


@pytest.mark.asyncio
async def test_a_stripe_refusal_is_reported_without_the_key() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API Key provided: rk_test_****_key"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(fx_source.FxSourceError) as raised:
            await fx_source.fetch_stripe_rates(
                secret_key="rk_test_real_key",
                api_version="v",
                to_currency="CAD",
                from_currencies=["USD"],
                client=client,
            )
    assert "HTTP 401" in str(raised.value)
    assert "rk_test_real_key" not in str(raised.value)


# Storing rates


def test_the_margin_is_added_on_top_of_the_base_rate() -> None:
    assert applied_rate(Decimal("1.3712"), Decimal("0")) == Decimal("1.3712000000")
    assert applied_rate(Decimal("1.3712"), Decimal("1.5")) == Decimal("1.3917680000")


@pytest.mark.asyncio
async def test_an_unchanged_rate_is_confirmed_in_place_until_an_hour_passes(db: AsyncSession) -> None:
    start = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    first = await _store_rate(db, at=start)
    again = await _store_rate(db, at=start + timedelta(minutes=5))
    assert again.id == first.id
    assert again.confirmed_at.replace(tzinfo=UTC) == start + timedelta(minutes=5)
    moved = await _store_rate(db, Decimal("1.3720"), at=start + timedelta(minutes=6))
    assert moved.id != first.id
    later = await _store_rate(db, Decimal("1.3720"), at=start + timedelta(minutes=6) + RATE_ROW_INTERVAL)
    assert later.id != moved.id
    assert len(list(await db.scalars(select(NrFxRate)))) == 3


@pytest.mark.asyncio
async def test_a_rate_past_its_max_age_is_stale_but_still_applied(db: AsyncSession) -> None:
    row = await _store_rate(db, at=datetime.now(UTC) - timedelta(minutes=91))
    assert is_stale(row, datetime.now(UTC), current_settings())
    conversion = await convert(db, Decimal("2"), "USD")
    assert conversion.credits == Decimal("2.742400") and conversion.rate_id == row.id


@pytest.mark.asyncio
async def test_conversion_without_any_stored_rate_is_refused(db: AsyncSession) -> None:
    with pytest.raises(FxRateUnavailableError):
        await convert(db, Decimal("1"), "USD")
    assert (await convert(db, Decimal("1"), "CAD")).credits == Decimal("1.000000")


# Charging in CAD


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_usd_charge_debits_cad_credits_and_records_the_rate(db: AsyncSession) -> None:
    rate = await _store_rate(db)
    org_id, org = await _funded_org(db)
    billed = BilledModel(provider="openai", model="gpt-x", open_weights=False, instance="openai")
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal("1.25"), billed=billed, tools=NO_TOOLS, description="openai:gpt-x"
    )
    await db.commit()
    [row] = await _consume_rows(db, org)
    assert row.amount == Decimal("1.714000")
    assert (row.source_amount, row.source_currency) == (Decimal("1.250000"), "USD")
    assert (row.fx_rate, row.fx_rate_id) == (Decimal("1.3712000000"), rate.id)
    assert (row.provider, row.instance, row.model) == ("openai", "openai", "gpt-x")
    assert json.loads(row.metadata_json or "{}")["fx"]["model"]["rate"] == "1.3712000000"
    assert await _balance(db, org) == Decimal("98.286000")


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_cad_priced_region_falls_back_to_its_provider_and_converts_at_one(db: AsyncSession) -> None:
    await _store_rate(db)
    db.add(NrPriceCurrency(provider="sovereign", currency="CAD", updated_at=datetime.now(UTC)))
    org_id, org = await _funded_org(db)
    billed = BilledModel(provider="vllm", model="llama", open_weights=True, instance="sovereign@yyz")
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal("0.40"), billed=billed, tools=NO_TOOLS
    )
    await db.commit()
    [row] = await _consume_rows(db, org)
    assert (row.amount, row.source_amount, row.source_currency) == (Decimal("0.400000"), Decimal("0.400000"), "CAD")
    assert (row.fx_rate, row.fx_rate_id) == (Decimal("1.0000000000"), None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_mixed_currency_charge_converts_each_part_at_its_own_currency(db: AsyncSession) -> None:
    await _store_rate(db)
    db.add(NrPriceCurrency(provider="sovereign", currency="CAD", updated_at=datetime.now(UTC)))
    org_id, org = await _funded_org(db)
    billed = BilledModel(provider="vllm", model="llama", open_weights=True, instance="sovereign")
    tools = {"web_search": ToolUse(calls=2, amount=Decimal("0.50"))}
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal("1.50"), billed=billed, tools=tools
    )
    await db.commit()
    [row] = await _consume_rows(db, org)
    # 1.00 CAD for the model, 0.50 USD of search at 1.3712.
    assert row.amount == Decimal("1.685600")
    assert (row.source_amount, row.source_currency, row.fx_rate) == (None, None, None)
    parts = json.loads(row.metadata_json or "{}")["fx"]
    assert parts["model"]["source_currency"] == "CAD" and parts["tools"]["credits"] == "0.685600"


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_split_free_credit_charge_keeps_the_source_amount_exact(db: AsyncSession) -> None:
    await _store_rate(db)
    org_id, org = await _funded_org(db)
    db.add(NrModelRule(provider="tokenhub", model="free-model", category="text", free_tier_scope="starter"))
    await grant_funds(
        org_id,
        GrantRequest(amount="0.333333", idempotency_key="lot", reason="Welcome credit", scope="starter"),
        db,
        "service",
        current_settings(),
    )
    billed = BilledModel(provider="openai", model="free-model", open_weights=True, instance="tokenhub")
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal("1.00"), billed=billed, tools=NO_TOOLS
    )
    await db.commit()
    rows = await _consume_rows(db, org)
    assert len(rows) == 2
    assert sum((row.amount for row in rows), Decimal(0)) == Decimal("1.371200")
    assert sum((row.source_amount or Decimal(0) for row in rows), Decimal(0)) == Decimal("1.000000")
    assert {row.scope for row in rows} == {"starter", "general"}
    lot = await db.scalar(select(NrCreditLot).execution_options(populate_existing=True))
    assert lot is not None and lot.remaining == Decimal("0")


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_hold_releases_the_credits_it_claimed_after_the_rate_moves(db: AsyncSession) -> None:
    await _store_rate(db)
    org_id, org = await _funded_org(db)
    adapter = NorthRouterBillingAdapter(db)
    await adapter.hold(organization_id=org_id, amount=Decimal("10"), hold_id="call-1")
    await db.commit()
    hold = await db.scalar(select(NrHold))
    assert hold is not None
    assert (hold.amount, hold.source_amount, hold.source_currency) == (Decimal("13.712000"), Decimal("10"), "USD")
    await _store_rate(db, Decimal("1.40"))
    await adapter.release_hold(organization_id=org_id, amount=Decimal("10"), hold_id="call-1")
    await db.commit()
    await db.refresh(hold)
    assert hold.state == "released"
    release = await db.scalar(select(NrLedgerEntry).where(NrLedgerEntry.type == "release"))
    assert release is not None and release.amount == Decimal("13.712000")
    assert await _balance(db, org) == Decimal("100.000000")


async def _hold_for_call(
    db: AsyncSession, org_id: uuid.UUID, amount: str, billed: BilledModel, hold_id: str
) -> Decimal:
    return await NorthRouterBillingAdapter(db).hold_for_call(
        organization_id=org_id,
        amount=Decimal(amount),
        billed=billed,
        actor_user_id=None,
        api_key_id=None,
        lasts=timedelta(minutes=15),
        hold_id=hold_id,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_call_hold_converts_at_its_instance_currency_and_returns_cores_amount(db: AsyncSession) -> None:
    await _store_rate(db)
    db.add(NrPriceCurrency(provider="sovereign", currency="CAD", updated_at=datetime.now(UTC)))
    org_id, _org = await _funded_org(db)
    usd = BilledModel(provider="openai", model="gpt-x", open_weights=False, instance="openai")
    cad = BilledModel(provider="vllm", model="llama", open_weights=True, instance="sovereign@yyz")
    assert await _hold_for_call(db, org_id, "10", usd, "usd-call") == Decimal("10.000000")
    assert await _hold_for_call(db, org_id, "10", cad, "cad-call") == Decimal("10.000000")
    # Placing a name again claims nothing more and answers what it holds, in core's amount.
    assert await _hold_for_call(db, org_id, "10", usd, "usd-call") == Decimal("10.000000")
    await db.commit()
    holds = {row.hold_id: row for row in await db.scalars(select(NrHold))}
    assert (holds["usd-call"].amount, holds["usd-call"].source_currency) == (Decimal("13.712000"), "USD")
    assert (holds["cad-call"].amount, holds["cad-call"].source_currency) == (Decimal("10.000000"), "CAD")


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_free_tier_call_holds_the_uncovered_credits_and_returns_that_share_of_cores_amount(
    db: AsyncSession,
) -> None:
    await _store_rate(db)
    org_id, _org = await _funded_org(db)
    db.add(NrModelRule(provider="tokenhub", model="free-model", category="text", free_tier_scope="starter"))
    await grant_funds(
        org_id,
        GrantRequest(amount="6.856", idempotency_key="lot", reason="Welcome credit", scope="starter"),
        db,
        "service",
        current_settings(),
    )
    billed = BilledModel(provider="openai", model="free-model", open_weights=True, instance="tokenhub")
    # 10 USD is 13.712 credits; the lot covers half, so half is held, standing for 5 of core's 10.
    assert await _hold_for_call(db, org_id, "10", billed, "free-call") == Decimal("5.000000")
    await db.commit()
    hold = await db.scalar(select(NrHold).where(NrHold.hold_id == "free-call"))
    assert hold is not None
    assert (hold.amount, hold.source_amount) == (Decimal("6.856000"), Decimal("5.000000"))


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_a_hold_larger_than_the_balance_in_credits_is_refused(db: AsyncSession) -> None:
    await _store_rate(db)
    org_id, _org = await _funded_org(db, "10")
    with pytest.raises(Exception) as raised:
        await NorthRouterBillingAdapter(db).hold(organization_id=org_id, amount=Decimal("8"), hold_id="big")
    assert getattr(raised.value, "available", None) == Decimal("10.000000")


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_with_no_rate_stored_calls_are_refused_before_any_work(db: AsyncSession) -> None:
    org_id, _org = await _funded_org(db)
    adapter = NorthRouterBillingAdapter(db)
    billed = BilledModel(provider="openai", model="gpt-x", open_weights=False, instance="openai")
    with pytest.raises(Exception, match="temporarily unavailable"):
        await adapter.require_funds_on_deposit(
            organization_id=org_id, billed=billed, tools=frozenset(), actor_user_id=None
        )
    assert not await adapter.has_funds_on_deposit(
        organization_id=org_id, billed=billed, tools=frozenset(), actor_user_id=None
    )
    with pytest.raises(Exception, match="temporarily unavailable"):
        await adapter.require_unheld_funds(organization_id=org_id)
    with pytest.raises(Exception, match="temporarily unavailable"):
        await adapter.hold(organization_id=org_id, amount=Decimal("1"), hold_id="no-rate")
    with pytest.raises(FxRateUnavailableError):
        await adapter.charge(organization_id=org_id, amount=Decimal("1"), billed=billed, tools=NO_TOOLS)


@pytest.mark.asyncio
async def test_a_refusal_carries_the_billing_link_when_one_is_configured(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_BILLING_URL", "https://app.northrouter.ca/billing")
    configure_from_environment()
    org_id, _org = await _funded_org(db, "0.50")
    with pytest.raises(Exception) as raised:
        await NorthRouterBillingAdapter(db).require_funds_on_deposit(
            organization_id=org_id, billed=None, tools=frozenset(), actor_user_id=None
        )
    assert getattr(raised.value, "action_url", None) == "https://app.northrouter.ca/billing"


# Routes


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


def _service_client(db: AsyncSession) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(db)), base_url="http://test")


@pytest.mark.asyncio
async def test_billing_config_is_readable_by_any_member_and_offers_no_purchase_by_default(db: AsyncSession) -> None:
    _org_id, member, _workspace, _key = await seed_tenancy_org(db, role="member")
    async with await _signed_in(db, member) as client:
        response = await client.get("/api/v1/nr/billing/me/config")
    assert response.status_code == 200
    assert response.json() == {
        "currency": "CAD",
        "purchases_enabled": False,
        "can_purchase": False,
        "purchase_blocked_reason": "unavailable",
        "automatic_tax": True,
        "presets": ["10.000000", "25.000000", "100.000000"],
        "min_purchase": "5.000000",
        "max_purchase": "500.000000",
        "min_available": "1.000000",
        "billing_url": None,
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_exchange_rates_show_source_age_and_provider_currencies(db: AsyncSession) -> None:
    await _store_rate(db)
    db.add(NrPriceCurrency(provider="sovereign", currency="CAD", updated_at=datetime.now(UTC)))
    db.add(NrPriceCurrency(provider="eurohost", currency="EUR", updated_at=datetime.now(UTC)))
    _org_id, member, _workspace, _key = await seed_tenancy_org(db, role="member")
    async with await _signed_in(db, member) as client:
        body = (await client.get("/api/v1/nr/billing/me/fx")).json()
    assert body["credit_currency"] == "CAD" and body["default_price_currency"] == "USD"
    eur, usd = body["rates"]
    assert eur == {"from_currency": "EUR", "to_currency": "CAD", "rate": None, "stale": True}
    assert (usd["from_currency"], usd["rate"], usd["source"], usd["stale"]) == ("USD", "1.3712000000", "stripe", False)
    assert body["price_currencies"] == [
        {"provider": "eurohost", "currency": "EUR"},
        {"provider": "sovereign", "currency": "CAD"},
    ]


@pytest.mark.asyncio
async def test_a_free_credit_grant_in_my_ledger_says_when_its_lot_expires(db: AsyncSession) -> None:
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    expires = (datetime.now(UTC) + timedelta(days=90)).replace(microsecond=0)
    for key, scope, expires_at in (("paid", "general", None), ("welcome", "starter", expires)):
        await grant_funds(
            org_id,
            GrantRequest(amount="5", idempotency_key=key, reason=key, scope=scope, expires_at=expires_at),
            db,
            "service",
            current_settings(),
        )
    await db.commit()
    async with await _signed_in(db, owner) as client:
        rows = (await client.get("/api/v1/nr/billing/me/ledger")).json()["data"]
    assert {row["description"]: row["expires_at"] for row in rows} == {
        "paid": None,
        "welcome": expires.isoformat(),
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_my_ledger_is_for_managers_and_funding_leaves_out_spending(db: AsyncSession) -> None:
    await _store_rate(db)
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    _, member, _workspace2, _key2 = await seed_tenancy_org(db, org_id=org_id, role="member")
    await grant_funds(
        org_id,
        GrantRequest(amount="20", idempotency_key="buy-1", reason="Credit purchase"),
        db,
        "service",
        current_settings(),
    )
    billed = BilledModel(provider="openai", model="gpt-x", open_weights=False, instance="openai")
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal("1"), billed=billed, tools=NO_TOOLS
    )
    await db.commit()

    async with await _signed_in(db, member) as client:
        assert (await client.get("/api/v1/nr/billing/me/ledger")).status_code == 403
    async with await _signed_in(db, owner) as client:
        funding = (await client.get("/api/v1/nr/billing/me/ledger")).json()["data"]
        everything = (await client.get("/api/v1/nr/billing/me/ledger", params={"kind": "all"})).json()["data"]
    assert [(row["type"], row["amount"], row["description"]) for row in funding] == [
        ("grant", "20.000000", "Credit purchase")
    ]
    assert "ref" not in funding[0]
    charge = everything[0]
    assert (charge["type"], charge["amount"], charge["source_amount"], charge["source_currency"]) == (
        "consume",
        "1.371200",
        "1.000000",
        "USD",
    )
    assert (charge["fx_rate"], charge["model"], charge["currency"]) == ("1.3712000000", "gpt-x", "CAD")


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_my_spend_sums_credits_per_group_with_source_amounts_and_rates(db: AsyncSession) -> None:
    await _store_rate(db)
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    await grant_funds(
        org_id, GrantRequest(amount="50", idempotency_key="buy", reason="Purchase"), db, "service", current_settings()
    )
    adapter = NorthRouterBillingAdapter(db)
    gpt = BilledModel(provider="openai", model="gpt-x", open_weights=False, instance="openai")
    claude = BilledModel(provider="anthropic", model="claude-y", open_weights=False, instance="anthropic")
    for billed, amount in ((gpt, "1"), (gpt, "2"), (claude, "0.5")):
        await adapter.charge(
            organization_id=org_id, amount=Decimal(amount), billed=billed, tools=NO_TOOLS, actor_user_id=owner.id
        )
    await db.commit()

    async with await _signed_in(db, owner) as client:
        by_model = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "model"})).json()
        by_user = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "user"})).json()
        by_day = (await client.get("/api/v1/nr/billing/me/spend", params={"group_by": "day"})).json()
        backwards = await client.get(
            "/api/v1/nr/billing/me/spend",
            params={"start": "2026-12-07T00:00:00Z", "end": "2026-12-06T00:00:00Z"},
        )
    assert by_model["total"] == {"credits": "4.799200", "free_credits": "0.000000"}
    assert [(row["key"], row["credits"]) for row in by_model["data"]] == [
        ("gpt-x", "4.113600"),
        ("claude-y", "0.685600"),
    ]
    assert by_model["data"][0]["source"] == [{"currency": "USD", "amount": "3.000000", "average_rate": "1.3712"}]
    assert [row["key"] for row in by_user["data"]] == [str(owner.id)]
    assert [row["key"] for row in by_day["data"]] == [datetime.now(UTC).date().isoformat()]
    assert backwards.status_code == 422


@pytest.mark.asyncio
async def test_refresh_needs_the_service_token_and_a_stripe_key(db: AsyncSession) -> None:
    async with _service_client(db) as client:
        assert (await client.post("/api/v1/nr/billing/fx/refresh")).status_code == 401
        response = await client.post("/api/v1/nr/billing/fx/refresh", headers=SERVICE)
    assert response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.usefixtures("usd_pricing")
async def test_refresh_stores_stripes_rate_and_reports_a_failure_as_bad_gateway(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_STRIPE_SECRET_KEY", "rk_test_refresh")
    monkeypatch.setenv("NORTHROUTER_FX_MARGIN_PERCENT", "1")
    configure_from_environment()
    asked: list[dict[str, Any]] = []

    async def fake_fetch(**kwargs: Any) -> list[fx_source.FxQuote]:
        asked.append(kwargs)
        body = json.loads(json.dumps(STRIPE_QUOTE), parse_float=Decimal)
        return fx_source.parse_quote(body, to_currency="CAD", from_currencies=["USD"])

    monkeypatch.setattr(fx_source, "fetch_stripe_rates", fake_fetch)
    async with _service_client(db) as client:
        response = await client.post("/api/v1/nr/billing/fx/refresh", headers=SERVICE)
        assert response.status_code == 200
        [stored] = response.json()["rates"]
        assert (stored["rate"], stored["base_rate"], stored["written"]) == ("1.3849120000", "1.3712000000", True)
        assert asked[0]["from_currencies"] == ["USD"] and asked[0]["secret_key"] == "rk_test_refresh"

        async def failing_fetch(**_kwargs: Any) -> list[fx_source.FxQuote]:
            raise fx_source.FxSourceError("Stripe refused the FX quote request with HTTP 500")

        monkeypatch.setattr(fx_source, "fetch_stripe_rates", failing_fetch)
        failed = await client.post("/api/v1/nr/billing/fx/refresh", headers=SERVICE)
    assert failed.status_code == 502
    latest = await latest_rate(db, "USD")
    assert latest is not None and latest.rate == Decimal("1.3849120000")
    assert (latest.reference_rate, latest.reference_provider) == (Decimal("1.3709400000"), "ecb")


@pytest.mark.asyncio
async def test_price_currencies_are_set_listed_and_cleared_by_the_service(db: AsyncSession) -> None:
    async with _service_client(db) as client:
        unauthorized = await client.put("/api/v1/nr/billing/price-currencies/sovereign", json={"currency": "CAD"})
        assert unauthorized.status_code == 401
        bad = await client.put(
            "/api/v1/nr/billing/price-currencies/sovereign", json={"currency": "cad"}, headers=SERVICE
        )
        assert bad.status_code == 422
        put = await client.put(
            "/api/v1/nr/billing/price-currencies/sovereign@yyz", json={"currency": "CAD"}, headers=SERVICE
        )
        assert put.json() == {"provider": "sovereign@yyz", "currency": "CAD"}
        listed = (await client.get("/api/v1/nr/billing/price-currencies", headers=SERVICE)).json()
        assert listed == {"default": "CAD", "tools": "CAD", "data": [{"provider": "sovereign@yyz", "currency": "CAD"}]}
        assert (await client.delete("/api/v1/nr/billing/price-currencies/sovereign@yyz", headers=SERVICE)).json() == {
            "deleted": True
        }
        missing = await client.delete("/api/v1/nr/billing/price-currencies/sovereign@yyz", headers=SERVICE)
    assert missing.status_code == 404


# Cutover


def _cutover_module() -> Any:
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "convert_balances_to_cad.py"
    spec = importlib.util.spec_from_file_location("convert_balances_to_cad", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_cutover_restates_balances_and_lots_once_and_keeps_the_ledger_summing(db: AsyncSession) -> None:
    cutover = _cutover_module()
    org_id, org = await _funded_org(db, "10")
    await grant_funds(
        org_id,
        GrantRequest(amount="2", idempotency_key="welcome", reason="Welcome credit", scope="starter"),
        db,
        "service",
        current_settings(),
    )
    _debtor_id, debtor = await _funded_org(db, "0")
    await post_ledger(db, org_id=debtor.id, entry_type="refund", amount=Decimal("-1"), ref="chargeback")
    await db.commit()

    org_pk, debtor_pk = org.id, debtor.id

    async def fresh(pk: uuid.UUID) -> NrOrg:
        row = await db.get(NrOrg, pk, populate_existing=True)
        assert row is not None
        return row

    dry = await cutover._convert_org(db, org, Decimal("1.3712"), apply=False)
    await db.rollback()
    org = await fresh(org_pk)
    assert len(dry) == 2 and await _balance(db, org) == Decimal("10.000000")

    for _ in range(2):
        for pk in (org_pk, debtor_pk):
            await cutover._convert_org(db, await fresh(pk), Decimal("1.3712"), apply=True)
            await db.commit()
    org, debtor = await fresh(org_pk), await fresh(debtor_pk)
    assert await _balance(db, org) == Decimal("13.712000")
    assert await _balance(db, debtor) == Decimal("-1.371200")
    lot = await db.scalar(select(NrCreditLot).execution_options(populate_existing=True))
    assert lot is not None and (lot.amount, lot.remaining) == (Decimal("2.742400"), Decimal("2.742400"))
    entries = list(await db.scalars(select(NrLedgerEntry).where(NrLedgerEntry.ref.like("fx-cutover:%"))))
    assert len(entries) == 3
    assert {entry.description for entry in entries} == {"Balance converted to CAD at 1 USD = 1.3712 CAD"}
