"""Credits are CAD: turn price-list amounts into credits at the newest stored exchange rate.

Core prices a call in the currency its provider bills (mostly USD) and hands the
adapter that amount. The adapter converts it here, at the newest rate the refresh
job stored, and never calls out to a rate source on the request path.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.core.config import REGION_SEPARATOR
from northrouter_billing.models import NrFxRate, NrPriceCurrency, _money, _rate
from northrouter_billing.settings import CREDIT_CURRENCY, BillingSettings

# A refresh that finds the rate unchanged writes a new row after this long anyway,
# so the history shows the rate held, not only when it moved.
RATE_ROW_INTERVAL = timedelta(hours=1)
_ONE = Decimal("1")
_HUNDRED = Decimal("100")


class FxRateUnavailableError(Exception):
    """No exchange rate has ever been stored for a currency a call is priced in."""

    def __init__(self, currency: str) -> None:
        super().__init__(f"No {currency} to {CREDIT_CURRENCY} exchange rate is stored yet")
        self.currency = currency


@dataclass(frozen=True)
class Conversion:
    """One price-list amount turned into credits, and the rate that did it."""

    source_amount: Decimal
    source_currency: str
    credits: Decimal
    rate: Decimal
    rate_id: uuid.UUID | None
    """The ``nr_fx_rates`` row applied, or ``None`` for an amount already in credits."""

    def audit(self) -> dict[str, str | None]:
        return {
            "source_amount": str(self.source_amount),
            "source_currency": self.source_currency,
            "credits": str(self.credits),
            "rate": str(self.rate),
            "rate_id": str(self.rate_id) if self.rate_id is not None else None,
        }


def instance_names(instance: str) -> list[str]:
    """The names a per-instance setting may be stored under, most specific first.

    A hosted provider's region (``name@slug``) falls back to the provider's own.
    """
    base, separator, _region = instance.rpartition(REGION_SEPARATOR)
    return [instance, base] if separator and base else [instance]


async def price_currency(session: AsyncSession, instance: str | None, settings: BillingSettings) -> str:
    """The currency ``instance`` prices its calls in; the configured default when it names none."""
    if instance is None:
        return settings.price_currency_default
    names = instance_names(instance)
    rows = {
        row.provider: row.currency
        for row in await session.scalars(select(NrPriceCurrency).where(NrPriceCurrency.provider.in_(names)))
    }
    for name in names:
        if name in rows:
            return rows[name]
    return settings.price_currency_default


async def latest_rate(session: AsyncSession, currency: str) -> NrFxRate | None:
    """The newest stored rate from ``currency`` into credits."""
    return await session.scalar(
        select(NrFxRate)
        .where(NrFxRate.from_currency == currency, NrFxRate.to_currency == CREDIT_CURRENCY)
        .order_by(NrFxRate.fetched_at.desc(), NrFxRate.id.desc())
        .limit(1)
    )


async def require_rate(session: AsyncSession, currency: str) -> None:
    """Raise :class:`FxRateUnavailableError` when a call priced in ``currency`` could not be converted."""
    if currency != CREDIT_CURRENCY and await latest_rate(session, currency) is None:
        raise FxRateUnavailableError(currency)


class RateBook:
    """Converts at the newest stored rate per currency, read once, so one charge never mixes two rates."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._rates: dict[str, tuple[Decimal, uuid.UUID]] = {}

    async def convert(self, amount: Decimal, currency: str) -> Conversion:
        """``amount`` of ``currency`` in credits, to six places, half up.

        Raises:
            FxRateUnavailableError: no rate for ``currency`` has been stored.

        """
        amount = _money(amount)
        if currency == CREDIT_CURRENCY:
            return Conversion(amount, currency, amount, _ONE, None)
        if currency not in self._rates:
            row = await latest_rate(self._session, currency)
            if row is None:
                raise FxRateUnavailableError(currency)
            self._rates[currency] = (_rate(row.rate), row.id)
        rate, rate_id = self._rates[currency]
        return Conversion(amount, currency, _money(amount * rate), rate, rate_id)


async def convert(session: AsyncSession, amount: Decimal, currency: str) -> Conversion:
    """``amount`` of ``currency`` in credits at the newest stored rate; see :meth:`RateBook.convert`."""
    return await RateBook(session).convert(amount, currency)


def applied_rate(base_rate: Decimal, margin_percent: Decimal) -> Decimal:
    """What a debit applies: the source's rate with the margin added on top."""
    return _rate(_rate(base_rate) * (_ONE + margin_percent / _HUNDRED))


async def record_rate(
    session: AsyncSession,
    *,
    from_currency: str,
    base_rate: Decimal,
    reference_rate: Decimal | None,
    reference_provider: str | None,
    source: str,
    source_ref: str | None,
    margin_percent: Decimal,
    now: datetime,
) -> tuple[NrFxRate, bool]:
    """Store a fetched rate, returning the row debits will now apply and whether it is new.

    An unchanged rate only moves the newest row's ``confirmed_at``, until
    :data:`RATE_ROW_INTERVAL` has passed since that row was written.
    """
    rate = applied_rate(base_rate, margin_percent)
    latest = await latest_rate(session, from_currency)
    if (
        latest is not None
        and _rate(latest.rate) == rate
        and _rate(latest.base_rate) == _rate(base_rate)
        and Decimal(latest.margin_percent) == margin_percent
        and now - _utc(latest.fetched_at) < RATE_ROW_INTERVAL
    ):
        latest.confirmed_at = now
        await session.flush()
        return latest, False
    row = NrFxRate(
        id=uuid.uuid4(),
        from_currency=from_currency,
        to_currency=CREDIT_CURRENCY,
        rate=rate,
        base_rate=_rate(base_rate),
        reference_rate=_rate(reference_rate) if reference_rate is not None else None,
        reference_provider=reference_provider,
        margin_percent=margin_percent,
        source=source,
        source_ref=source_ref,
        fetched_at=now,
        confirmed_at=now,
    )
    session.add(row)
    await session.flush()
    return row, True


def is_stale(rate: NrFxRate, now: datetime, settings: BillingSettings) -> bool:
    """Whether the rate's source last confirmed it longer ago than the configured maximum age."""
    return now - _utc(rate.confirmed_at) > timedelta(minutes=settings.fx_max_age_minutes)


def currencies_in_use(defaults: Iterable[str], configured: Iterable[str]) -> list[str]:
    """Every currency a call can be priced in other than credits, in a stable order."""
    return sorted({*defaults, *configured} - {CREDIT_CURRENCY})


def rate_view(rate: NrFxRate, now: datetime, settings: BillingSettings) -> dict[str, Any]:
    """A stored rate as the dashboard shows it."""
    return {
        "from_currency": rate.from_currency,
        "to_currency": rate.to_currency,
        "rate": str(_rate(rate.rate)),
        "base_rate": str(_rate(rate.base_rate)),
        "reference_rate": str(_rate(rate.reference_rate)) if rate.reference_rate is not None else None,
        "reference_provider": rate.reference_provider,
        "margin_percent": str(rate.margin_percent),
        "source": rate.source,
        "fetched_at": _utc(rate.fetched_at).isoformat(),
        "confirmed_at": _utc(rate.confirmed_at).isoformat(),
        "stale": is_stale(rate, now, settings),
    }


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
