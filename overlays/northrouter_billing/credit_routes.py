"""CAD credit routes: the dashboard's billing reads, and the exchange-rate maintenance the operator runs.

Session routes read the caller's active organization, as ``/me/account`` does.
Exchange-rate maintenance takes the billing service token or the master key.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute
from sqlalchemy.sql.elements import ColumnElement

import northrouter_billing.fx_source as fx_source
from gateway.api.deps import get_current_identity, get_db
from gateway.exceptions.organizations_exceptions import NotAuthorizedError
from gateway.models.tenancy import MANAGEMENT_ROLES
from gateway.models.tenancy import User as TenancyUser
from gateway.services.tenancy import OrganizationService
from northrouter_billing import notifications
from northrouter_billing.fx import (
    FxRateRejectedError,
    _utc,
    currencies_in_use,
    is_stale,
    latest_rate,
    rate_view,
    record_rate,
)
from northrouter_billing.grants import LOT_GRANT_REF_PREFIX
from northrouter_billing.models import (
    NrCreditLot,
    NrFxRate,
    NrGrantEvent,
    NrLedgerEntry,
    NrOrg,
    NrPriceCurrency,
    _money,
)
from northrouter_billing.purchase_limits import purchase_limit
from northrouter_billing.purchases import PURCHASE_GRANT_PREFIX, SALES_TAX_ALLOWANCE_PERCENT, quote_purchase
from northrouter_billing.routes import (
    _HIDDEN_LEDGER_TYPES,
    SettingsDep,
    _decode_cursor,
    _encode_cursor,
    ledger_row,
    require_billing_service,
)
from northrouter_billing.settings import CREDIT_CURRENCY, FX_FALLBACK_BANK_OF_CANADA, BillingSettings

credit_router = APIRouter(prefix="/nr/billing", tags=["NorthRouter billing"])
logger = logging.getLogger(__name__)

# Ledger entries that move credits in or out other than by spending them.
FUNDING_TYPES = ("grant", "refund", "expire")
MAX_SPEND_RANGE = timedelta(days=366)
DEFAULT_SPEND_RANGE = timedelta(days=30)
_CURRENCY_PATTERN = r"^[A-Z]{3}$"
_ZERO = _money(0)


class FxRefreshRequest(BaseModel):
    """An operator's refresh: ``accept_change`` stores a rate even if it moved more than the change limit."""

    model_config = ConfigDict(extra="forbid")

    accept_change: bool = False


class PriceCurrencyRequest(BaseModel):
    """The currency one provider instance's prices are in."""

    model_config = ConfigDict(extra="forbid")

    currency: str = Field(pattern=_CURRENCY_PATTERN, description="ISO 4217 code, upper case, such as USD or CAD.")


async def _caller_org(identity: TenancyUser, db: AsyncSession, *, manager: bool) -> tuple[uuid.UUID, NrOrg | None, str]:
    """The caller's active organization, its billing row if any, and the caller's role there.

    Raises:
        NotAuthorizedError: the caller is not an active member, or ``manager`` is
            asked for and the caller is not an owner or admin.

    """
    organizations = OrganizationService(db, membership_listener=None)
    active_org = await organizations.get_active_organization_for_user(identity)
    membership = await organizations.members.get_active_by_organization_and_user(active_org.id, identity.id)
    if membership is None or (manager and membership.role not in MANAGEMENT_ROLES):
        raise NotAuthorizedError
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == active_org.id))
    return active_org.id, org, membership.role


@credit_router.get("/me/config")
async def get_my_billing_config(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """What the dashboard needs to show billing without hardcoding anything: currency, purchase options, the floor."""
    _org_id, org, role = await _caller_org(identity, db, manager=False)
    # ``purchases_enabled`` is the deployment's switch, which also says purchase history can be read.
    # An organization an operator has not allowed keeps its history and cannot start a purchase.
    purchases_enabled = settings.purchases_enabled
    blocked: str | None = None
    if not purchases_enabled:
        blocked = "unavailable"
    elif org is None or not org.purchases_allowed:
        blocked = "not_allowed"
    elif role not in MANAGEMENT_ROLES:
        blocked = "not_a_manager"
    elif org is not None and org.status == "suspended":
        blocked = "suspended"
    elif identity.email_verified_at is None:
        blocked = "email_unverified"
    # The organization's own limit, once it may buy at all: the most the next checkout may buy, and
    # the room left in its window. Members see it too, so the dashboard can say why a button is off.
    # The caller's own open checkouts are left out: a new checkout expires them if it needs their room.
    limit = None
    max_purchase = settings.purchase_max
    if purchases_enabled and org is not None and org.purchases_allowed:
        limit = await purchase_limit(db, settings, org, datetime.now(UTC), releasing=identity.id)
        max_purchase = limit.max_purchase
        if blocked is None and limit.reached(settings.purchase_min):
            blocked = "limit_reached"
    return {
        "currency": CREDIT_CURRENCY,
        "purchases_enabled": purchases_enabled,
        "can_purchase": blocked is None,
        "purchase_blocked_reason": blocked,
        "automatic_tax": settings.stripe_automatic_tax,
        "presets": [str(_money(value)) for value in settings.purchase_presets],
        "preset_quotes": [quote_purchase(value, settings).view() for value in settings.purchase_presets],
        "service_fee": {
            "percent": format(settings.stripe_fee_percent.normalize(), "f"),
            "fixed": f"{settings.stripe_fee_fixed:.2f}",
            "tax_allowance_percent": str(SALES_TAX_ALLOWANCE_PERCENT) if settings.stripe_automatic_tax else "0",
        },
        "invoices_enabled": settings.stripe_invoice_creation,
        "min_purchase": str(_money(settings.purchase_min)),
        "max_purchase": str(_money(max_purchase)),
        "purchase_limit": limit.customer_view(settings.purchase_min) if limit is not None else None,
        "min_available": str(_money(settings.min_available)),
        "billing_url": settings.billing_url,
    }


@credit_router.get("/me/fx")
async def get_my_exchange_rates(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """The exchange rates debits apply now, where they come from, and which providers price in what.

    A currency that calls can be priced in but no rate has been stored for is
    listed with ``rate: null``; calls priced in it are refused until one is.
    """
    await _caller_org(identity, db, manager=False)
    return await _exchange_rates(db, settings)


async def _exchange_rates(db: AsyncSession, settings: BillingSettings) -> dict[str, Any]:
    now = datetime.now(UTC)
    overrides = list(await db.scalars(select(NrPriceCurrency).order_by(NrPriceCurrency.provider)))
    currencies = currencies_in_use(
        (settings.price_currency_default, settings.tool_price_currency), (row.currency for row in overrides)
    )
    rates: list[dict[str, Any]] = []
    for currency in currencies:
        row = await latest_rate(db, currency)
        rates.append(
            rate_view(row, now, settings)
            if row is not None
            else {"from_currency": currency, "to_currency": CREDIT_CURRENCY, "rate": None, "stale": True}
        )
    return {
        "credit_currency": CREDIT_CURRENCY,
        "default_price_currency": settings.price_currency_default,
        "tool_price_currency": settings.tool_price_currency,
        "margin_percent": str(settings.fx_margin_percent),
        "max_age_minutes": settings.fx_max_age_minutes,
        "rates": rates,
        "price_currencies": [{"provider": row.provider, "currency": row.currency} for row in overrides],
    }


@credit_router.get("/me/ledger")
async def get_my_ledger(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    kind: Annotated[Literal["funding", "all"], Query()] = "funding",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> dict[str, Any]:
    """The caller's organization's credit ledger, newest first; owners and admins only.

    ``funding`` (the default) is credits in and out other than spending:
    purchases, refunds, adjustments, free credit and its expiry. ``all`` adds
    every charge, each with the source amount and rate it was converted at.
    A purchase's row carries its ``purchase_id``, the Checkout Session that
    ``/me/purchases/{id}/receipt`` and ``/invoice`` open; a free-credit grant's
    row carries its lot's ``expires_at``. Both are ``null`` on every other row.
    """
    _org_id, org, _role = await _caller_org(identity, db, manager=True)
    if org is None:
        return {"data": [], "next_cursor": None}
    query = select(NrLedgerEntry).where(NrLedgerEntry.org_id == org.id)
    if kind == "funding":
        query = query.where(NrLedgerEntry.type.in_(FUNDING_TYPES))
    else:
        query = query.where(NrLedgerEntry.type.not_in(_HIDDEN_LEDGER_TYPES))
    if cursor is not None:
        after_created_at, after_id = _decode_cursor(cursor)
        query = query.where(
            or_(
                NrLedgerEntry.created_at < after_created_at,
                and_(NrLedgerEntry.created_at == after_created_at, NrLedgerEntry.id < after_id),
            )
        )
    entries = list(
        await db.scalars(query.order_by(NrLedgerEntry.created_at.desc(), NrLedgerEntry.id.desc()).limit(limit + 1))
    )
    page, more = entries[:limit], len(entries) > limit
    purchases = await _purchase_ids(db, page)
    expiries = await _lot_expiries(db, org.id, page)
    return {
        "data": [
            {
                **ledger_row(entry, internal=False),
                "purchase_id": purchases.get(entry.id),
                "expires_at": expiries.get(entry.id),
            }
            for entry in page
        ],
        "next_cursor": _encode_cursor(page[-1]) if more and page else None,
    }


async def _lot_expiries(db: AsyncSession, org_id: uuid.UUID, entries: list[NrLedgerEntry]) -> dict[uuid.UUID, str]:
    """When each free-credit grant's lot expires; a lot with no expiry is left out."""
    lots: dict[uuid.UUID, uuid.UUID] = {}
    for entry in entries:
        if entry.type == "grant" and entry.ref is not None and entry.ref.startswith(LOT_GRANT_REF_PREFIX):
            try:
                lots[uuid.UUID(entry.ref.removeprefix(LOT_GRANT_REF_PREFIX))] = entry.id
            except ValueError:
                continue
    if not lots:
        return {}
    found = await db.execute(
        select(NrCreditLot.id, NrCreditLot.expires_at).where(NrCreditLot.org_id == org_id, NrCreditLot.id.in_(lots))
    )
    return {lots[lot_id]: _utc_iso(expires_at) for lot_id, expires_at in found.all() if expires_at is not None}


def _utc_iso(value: datetime) -> str:
    return (value if value.tzinfo is not None else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()


async def _purchase_ids(db: AsyncSession, entries: list[NrLedgerEntry]) -> dict[uuid.UUID, str]:
    """The Checkout Session behind each purchase's ledger entry, which names its receipt and invoice."""
    ids = [entry.id for entry in entries if entry.type == "grant"]
    if not ids:
        return {}
    found = await db.execute(
        select(NrGrantEvent.ledger_entry_id, NrGrantEvent.idempotency_key).where(
            NrGrantEvent.ledger_entry_id.in_(ids), NrGrantEvent.idempotency_key.startswith(PURCHASE_GRANT_PREFIX)
        )
    )
    return {entry_id: key.removeprefix(PURCHASE_GRANT_PREFIX) for entry_id, key in found.all() if entry_id is not None}


SpendGroup = Literal["model", "provider", "instance", "api_key", "user", "day"]


def _group_column(group_by: SpendGroup, dialect: str) -> ColumnElement[Any] | QueryableAttribute[Any]:
    if group_by == "day":
        # A UTC calendar day, whatever the database session's time zone.
        if dialect == "postgresql":
            return func.date(func.timezone("UTC", NrLedgerEntry.created_at))
        return func.date(NrLedgerEntry.created_at)
    columns: dict[str, QueryableAttribute[Any]] = {
        "model": NrLedgerEntry.model,
        "provider": NrLedgerEntry.provider,
        "instance": NrLedgerEntry.instance,
        "api_key": NrLedgerEntry.api_key_id,
        "user": NrLedgerEntry.actor_user_id,
    }
    return columns[group_by]


@credit_router.get("/me/spend")
async def get_my_spend(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    group_by: Annotated[SpendGroup, Query()] = "model",
    start: Annotated[AwareDatetime | None, Query()] = None,
    end: Annotated[AwareDatetime | None, Query()] = None,
) -> dict[str, Any]:
    """Credits the caller's organization spent in ``[start, end)``, summed per group; owners and admins only.

    ``credits`` is what the balance paid and ``free_credits`` what free credit
    paid. ``source`` is what core priced the same spending at, per currency, and
    ``average_rate`` the rate those amounts were converted at on average.
    ``estimated_cad`` restates the source amounts at the newest stored rate, margin
    included — what the same spending would cost today, paid and free together — and
    is null when some source currency has no stored rate or some credits carry no
    source at all. Spending from before CAD credits was stamped by ``nr_0010`` and,
    for paid (``general``) rows, re-metered by ``nr_0011`` at the rate stored then;
    free-tier draws keep their rate-1 stamp. Estimates still track the newest rate
    while recorded debits stay where the rate was.
    Defaults to the last 30 days; at most 366.
    """
    _org_id, org, _role = await _caller_org(identity, db, manager=True)
    end_at = (end or datetime.now(UTC)).astimezone(UTC)
    start_at = (start or end_at - DEFAULT_SPEND_RANGE).astimezone(UTC)
    if start_at >= end_at:
        raise HTTPException(status_code=422, detail="start must be before end")
    if end_at - start_at > MAX_SPEND_RANGE:
        raise HTTPException(status_code=422, detail="the range must be at most 366 days")
    result: dict[str, Any] = {
        "currency": CREDIT_CURRENCY,
        "group_by": group_by,
        "start": start_at.isoformat(),
        "end": end_at.isoformat(),
        "total": {"credits": str(_ZERO), "free_credits": str(_ZERO), "estimated_cad": str(_ZERO)},
        "data": [],
    }
    if org is None:
        return result

    key = _group_column(group_by, db.get_bind().dialect.name).label("key")
    paid = (NrLedgerEntry.scope == "general").label("paid")
    rows = await db.execute(
        select(
            key,
            paid,
            NrLedgerEntry.source_currency,
            func.coalesce(func.sum(NrLedgerEntry.amount), 0),
            func.coalesce(func.sum(NrLedgerEntry.source_amount), 0),
        )
        .where(
            NrLedgerEntry.org_id == org.id,
            NrLedgerEntry.type == "consume",
            NrLedgerEntry.created_at >= start_at,
            NrLedgerEntry.created_at < end_at,
        )
        .group_by(key, paid, NrLedgerEntry.source_currency)
    )
    groups: dict[str | None, dict[str, Any]] = {}
    for group_key, is_paid, source_currency, credits, source_amount in rows:
        label = None if group_key is None else str(group_key)
        group = groups.setdefault(
            label,
            {"key": label, "credits": _ZERO, "free_credits": _ZERO, "source": {}, "converted": {}, "sourceless": False},
        )
        credits = _money(Decimal(str(credits)))
        group["credits" if is_paid else "free_credits"] += credits
        if source_currency is not None:
            group["source"][source_currency] = group["source"].get(source_currency, _ZERO) + _money(
                Decimal(str(source_amount))
            )
            group["converted"][source_currency] = group["converted"].get(source_currency, _ZERO) + credits
        elif credits > 0:
            # Credits with no source cannot be estimated; the group must say so, not undercount.
            group["sourceless"] = True

    total_paid = sum((group["credits"] for group in groups.values()), _ZERO)
    total_free = sum((group["free_credits"] for group in groups.values()), _ZERO)

    rate_cache: dict[str, Decimal | None] = {}

    async def estimate_cad(group: dict[str, Any]) -> Decimal | None:
        """What the group's source amounts would cost at the newest stored rates.

        Null when the group holds sourceless credits or a currency with no stored
        rate. Each currency is read once per request, so groups never mix two rates.
        """
        if group["sourceless"]:
            return None
        estimate = _ZERO
        for currency, amount in group["source"].items():
            if currency == CREDIT_CURRENCY:
                estimate += amount
                continue
            if currency not in rate_cache:
                rate = await latest_rate(db, currency)
                rate_cache[currency] = None if rate is None else rate.rate
            rate_value = rate_cache[currency]
            if rate_value is None:
                return None
            estimate += _money(amount * rate_value)
        return _money(estimate)

    data: list[dict[str, Any]] = []
    total_estimate = _ZERO
    estimate_known = True
    for group in sorted(
        groups.values(),
        key=lambda group: (-(group["credits"] + group["free_credits"]), group["key"] or ""),
    ):
        estimate = await estimate_cad(group)
        if estimate is None:
            estimate_known = False
        else:
            total_estimate = _money(total_estimate + estimate)
        data.append(
            {
                "key": group["key"],
                "credits": str(_money(group["credits"])),
                "free_credits": str(_money(group["free_credits"])),
                "estimated_cad": None if estimate is None else str(estimate),
                "source": [
                    {
                        "currency": currency,
                        "amount": str(_money(amount)),
                        "average_rate": (
                            str((group["converted"][currency] / amount).quantize(Decimal("0.0001")))
                            if amount > 0 and currency != CREDIT_CURRENCY
                            else None
                        ),
                    }
                    for currency, amount in sorted(group["source"].items())
                ],
            }
        )
    result["total"] = {
        "credits": str(_money(total_paid)),
        "free_credits": str(_money(total_free)),
        "estimated_cad": str(total_estimate) if estimate_known else None,
    }
    result["data"] = data
    return result


@credit_router.post("/fx/refresh")
async def refresh_exchange_rates(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
    body: FxRefreshRequest | None = None,
) -> dict[str, Any]:
    """Fetch the rate from every currency calls are priced in into credits. Run from cron.

    Stripe is asked first when it is configured. If it is not configured, fails,
    or its rate moved more than ``NORTHROUTER_FX_MAX_CHANGE_PERCENT`` from the
    stored one, the Bank of Canada is asked instead (unless
    ``NORTHROUTER_FX_FALLBACK=none``), its rate held to the same limit; when
    Stripe was configured and failed or was refused, the operator is alerted
    once per Stripe outage. Answers ``503`` only when no source is configured at
    all (no Stripe key and ``NORTHROUTER_FX_FALLBACK=none``), and ``502`` when
    no source gave a rate that could be stored; the rates already stored keep
    being applied. After checking a real move, an operator stores it with
    ``{"accept_change": true}``.
    """
    stripe_key = settings.stripe_secret_key
    configured = await db.scalars(select(NrPriceCurrency.currency).distinct())
    currencies = currencies_in_use((settings.price_currency_default, settings.tool_price_currency), configured)
    if not currencies:
        return {"rates": []}
    accept_change = body is not None and body.accept_change

    async def from_bank_of_canada() -> list[fx_source.FxQuote]:
        return await fx_source.fetch_bank_of_canada_rates(to_currency=CREDIT_CURRENCY, from_currencies=currencies)

    sources: list[tuple[str, Callable[[], Awaitable[list[fx_source.FxQuote]]]]] = []
    if stripe_key is not None:

        async def from_stripe() -> list[fx_source.FxQuote]:
            return await fx_source.fetch_stripe_rates(
                secret_key=stripe_key,
                api_version=settings.fx_stripe_api_version,
                to_currency=CREDIT_CURRENCY,
                from_currencies=currencies,
            )

        sources.append((fx_source.SOURCE, from_stripe))
    if settings.fx_fallback == FX_FALLBACK_BANK_OF_CANADA:
        sources.append((fx_source.BANK_OF_CANADA_SOURCE, from_bank_of_canada))
    if not sources:
        raise HTTPException(
            status_code=503,
            detail="No exchange-rate source is configured: set NORTHROUTER_STRIPE_SECRET_KEY "
            "or leave NORTHROUTER_FX_FALLBACK at its default.",
        )
    failures: list[dict[str, str]] = []
    for source, fetch in sources:
        now = datetime.now(UTC)
        refreshed: list[dict[str, Any]] = []
        try:
            for quote in await fetch():
                row, written = await record_rate(
                    db,
                    from_currency=quote.from_currency,
                    base_rate=quote.base_rate,
                    reference_rate=quote.reference_rate,
                    reference_provider=quote.reference_provider,
                    source=quote.source,
                    source_ref=quote.quote_id,
                    margin_percent=settings.fx_margin_percent,
                    now=now,
                    max_change_percent=None if accept_change else settings.fx_max_change_percent,
                )
                refreshed.append({**rate_view(row, now, settings), "written": written})
        except (fx_source.FxSourceError, FxRateRejectedError) as exc:
            # Nothing from a source is stored unless every one of its rates is.
            await db.rollback()
            logger.error("Exchange-rate refresh from %s failed: %s", source, exc)
            failures.append({"source": source, "error": str(exc)})
            continue
        if failures:
            logger.warning("Exchange rates refreshed from the fallback %s", source)
            await _alert_fell_back(db, source, refreshed, failures)
        await db.commit()
        return {"rates": refreshed, "source": source, "failures": failures}
    logger.error("Exchange-rate refresh failed from every source; the stored rates stay in use")
    await _alert_rates_failing(db, currencies, failures, settings)
    raise HTTPException(
        status_code=502,
        detail="; ".join(f"{failure['source']}: {failure['error']}" for failure in failures),
    )


_SOURCE_NAMES = {fx_source.SOURCE: "Stripe", fx_source.BANK_OF_CANADA_SOURCE: "the Bank of Canada"}


async def _alert_fell_back(
    db: AsyncSession, source: str, refreshed: list[dict[str, Any]], failures: list[dict[str, str]]
) -> None:
    """Tell the operator, in the refresh's transaction, that Stripe failed and a fallback source was used.

    Keyed by when Stripe last confirmed a rate, so one Stripe outage alerts once,
    however many refreshes it spans, and a new outage after Stripe recovers alerts again.
    """
    last = await db.scalar(select(func.max(NrFxRate.confirmed_at)).where(NrFxRate.source == fx_source.SOURCE))
    since = _utc_iso(last) if last is not None else None
    name = _SOURCE_NAMES.get(source, source)
    await notifications.alert_operator(
        db,
        key=f"fx-fallback:{since or 'never'}",
        title=f"Exchange rates were refreshed from {name} because Stripe failed",
        lines=[
            f"Stripe did not return usable exchange rates, so the refresh stored rates from {name}.",
            f"Stripe last confirmed a rate at {since}." if since else "No rate from Stripe has been stored yet.",
            "",
            *(f"{failure['source']}: {failure['error']}" for failure in failures),
            "",
            "Rates stored:",
            *(f"1 {rate['from_currency']} = {rate['rate']} {rate['to_currency']}" for rate in refreshed),
            "",
            "This alert is sent once per Stripe outage. Another is sent if Stripe fails again after it recovers.",
            "If Stripe's rate was refused because it moved more than the change limit, and the move is real,",
            'store it with POST /fx/refresh {"accept_change": true}.',
        ],
    )


async def _alert_rates_failing(
    db: AsyncSession, currencies: list[str], failures: list[dict[str, str]], settings: BillingSettings
) -> None:
    """Tell the operator once a currency's rate is stale or missing and no source can refresh it.

    Keyed by the rate row and when it was last confirmed, so a run of failed
    refreshes alerts once per stale rate, not every 30 minutes.
    """
    now = datetime.now(UTC)
    errors = [f"{failure['source']}: {failure['error']}" for failure in failures]
    for currency in currencies:
        rate = await latest_rate(db, currency)
        if rate is None:
            key, state = f"fx-missing:{currency}:{now.date().isoformat()}", "No rate is stored"
        elif is_stale(rate, now, settings):
            confirmed = _utc(rate.confirmed_at)
            key, state = (
                f"fx-stale:{currency}:{rate.id}:{confirmed.isoformat()}",
                f"Last confirmed {confirmed.isoformat()}",
            )
        else:
            continue
        await notifications.alert_operator(
            db,
            key=key,
            title=f"The {currency} exchange rate cannot be refreshed",
            lines=[
                state,
                f"New calls priced in {currency} are refused {settings.fx_refuse_after_hours} hours after",
                "the last confirmation.",
                "",
                *errors,
                "",
                "If the rate really moved more than the change limit, store it with",
                'POST /fx/refresh {"accept_change": true}.',
            ],
        )
    await db.commit()


@credit_router.get("/price-currencies")
async def list_price_currencies(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """The currency each provider instance prices in, where it differs from the default."""
    rows = await db.scalars(select(NrPriceCurrency).order_by(NrPriceCurrency.provider))
    return {
        "default": settings.price_currency_default,
        "tools": settings.tool_price_currency,
        "data": [{"provider": row.provider, "currency": row.currency} for row in rows],
    }


@credit_router.put("/price-currencies/{provider}")
async def set_price_currency(
    provider: str,
    body: PriceCurrencyRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, str]:
    """Say which currency one provider instance (or a region of one, ``name@slug``) prices in.

    Takes effect on the next call: debits convert from this currency at the newest stored rate.
    """
    provider = provider.strip()
    if not provider or len(provider) > 128:
        raise HTTPException(status_code=422, detail="provider must be 1 to 128 characters")
    row = await db.get(NrPriceCurrency, provider)
    if row is None:
        db.add(NrPriceCurrency(provider=provider, currency=body.currency, updated_at=datetime.now(UTC)))
    else:
        row.currency = body.currency
        row.updated_at = datetime.now(UTC)
    await db.commit()
    logger.info("Provider %s now prices in %s", provider, body.currency)
    return {"provider": provider, "currency": body.currency}


@credit_router.delete("/price-currencies/{provider}")
async def delete_price_currency(
    provider: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, bool]:
    """Return one provider instance to the default price currency."""
    row = await db.get(NrPriceCurrency, provider.strip())
    if row is None:
        raise HTTPException(status_code=404, detail="no price currency is set for that provider")
    await db.delete(row)
    await db.commit()
    return {"deleted": True}
