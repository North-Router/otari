"""Exchange rates from Stripe's FX Quotes API.

The one place that knows where rates come from. FX Quotes is a Stripe *preview*
API: it is served only under a preview ``Stripe-Version``, which this module pins
from settings, and its response shape is pinned by a contract test. A quote with
``lock_duration=none`` locks nothing and Stripe does not charge for it.

``exchange_rate`` and ``rate_details.base_rate`` are units of ``to_currency`` per
one unit of the ``from_currency`` they are keyed under. ``base_rate`` is Stripe's
rate before its own FX fee; no money is converted through Stripe here, so that is
the rate the overlay starts from.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

STRIPE_FX_QUOTES_URL = "https://api.stripe.com/v1/fx_quotes"
SOURCE = "stripe"
_TIMEOUT = httpx.Timeout(10.0)


class FxSourceError(Exception):
    """The rate source could not be reached or answered with something unusable.

    The message is safe to log: it never carries the API key.
    """


@dataclass(frozen=True)
class FxQuote:
    """One currency's rate into ``to_currency``, as the source gave it."""

    from_currency: str
    to_currency: str
    base_rate: Decimal
    exchange_rate: Decimal | None
    reference_rate: Decimal | None
    reference_provider: str | None
    quote_id: str | None


def _positive(value: Any, field: str) -> Decimal:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise FxSourceError(f"Stripe FX quote field {field} is not a number") from exc
    if not number.is_finite() or number <= 0:
        raise FxSourceError(f"Stripe FX quote field {field} is not a positive number")
    return number


def _optional_positive(value: Any, field: str) -> Decimal | None:
    return None if value is None else _positive(value, field)


def parse_quote(body: Any, *, to_currency: str, from_currencies: Iterable[str]) -> list[FxQuote]:
    """Read the rates out of an ``fx_quote`` object, insisting on every currency asked for."""
    if not isinstance(body, dict) or body.get("object") != "fx_quote":
        raise FxSourceError("Stripe answered with something other than an fx_quote")
    if str(body.get("to_currency", "")).upper() != to_currency:
        raise FxSourceError("Stripe's fx_quote is for a different to_currency")
    rates = body.get("rates")
    if not isinstance(rates, dict):
        raise FxSourceError("Stripe's fx_quote has no rates")
    quote_id = body.get("id") if isinstance(body.get("id"), str) else None
    quotes: list[FxQuote] = []
    for currency in from_currencies:
        entry = rates.get(currency.lower())
        if not isinstance(entry, dict):
            raise FxSourceError(f"Stripe's fx_quote has no rate for {currency}")
        details = entry.get("rate_details")
        if not isinstance(details, dict):
            raise FxSourceError(f"Stripe's fx_quote has no rate_details for {currency}")
        provider = details.get("reference_rate_provider")
        quotes.append(
            FxQuote(
                from_currency=currency,
                to_currency=to_currency,
                base_rate=_positive(details.get("base_rate"), f"rates.{currency.lower()}.rate_details.base_rate"),
                exchange_rate=_optional_positive(entry.get("exchange_rate"), f"rates.{currency.lower()}.exchange_rate"),
                reference_rate=_optional_positive(
                    details.get("reference_rate"), f"rates.{currency.lower()}.rate_details.reference_rate"
                ),
                reference_provider=provider[:32] if isinstance(provider, str) and provider else None,
                quote_id=quote_id,
            )
        )
    return quotes


async def fetch_stripe_rates(
    *,
    secret_key: str,
    api_version: str,
    to_currency: str,
    from_currencies: Iterable[str],
    client: httpx.AsyncClient | None = None,
) -> list[FxQuote]:
    """Ask Stripe for an unlocked quote from each of ``from_currencies`` into ``to_currency``.

    Raises:
        FxSourceError: Stripe could not be reached, refused, or answered with an
            unusable quote.

    """
    wanted = sorted({currency.upper() for currency in from_currencies})
    if not wanted:
        return []
    form: dict[str, str | list[str]] = {
        "to_currency": to_currency.lower(),
        "lock_duration": "none",
        "from_currencies[]": [currency.lower() for currency in wanted],
    }
    headers = {"Authorization": f"Bearer {secret_key}", "Stripe-Version": api_version}
    owned = client is None
    http = client if client is not None else httpx.AsyncClient(timeout=_TIMEOUT)
    try:
        response = await http.post(STRIPE_FX_QUOTES_URL, data=form, headers=headers)
    except httpx.HTTPError as exc:
        raise FxSourceError(f"Stripe FX quote request failed: {type(exc).__name__}") from exc
    finally:
        if owned:
            await http.aclose()
    try:
        # Parse decimals as Decimal, so no rate passes through binary floating point.
        body = json.loads(response.text, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        raise FxSourceError(f"Stripe FX quote response (HTTP {response.status_code}) is not JSON") from exc
    if response.status_code != 200:
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        detail = f": {str(message)[:200]}" if message else ""
        raise FxSourceError(f"Stripe refused the FX quote request with HTTP {response.status_code}{detail}")
    return parse_quote(body, to_currency=to_currency.upper(), from_currencies=wanted)
