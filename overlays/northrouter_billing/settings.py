"""The overlay's environment configuration, validated once when the overlay is bound."""

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from northrouter_billing.models import MONEY_MAX, _money

MIN_SERVICE_TOKEN_LENGTH = 32
DEFAULT_CONCURRENCY_LIMIT = 8
DEFAULT_MIN_AVAILABLE = Decimal("1.00")
DEFAULT_MAX_GRANT = Decimal("10000")
DEFAULT_FREE_CREDIT_EXPIRY_DAYS = 365
# What a signup that founds its own organization is granted in free credit, in credits (CAD);
# zero grants nothing, so a deployment that wants no signup credit never pays for one.
DEFAULT_SIGNUP_GRANT_CREDITS = Decimal("0")
# What the balance and every ledger amount are counted in: 1 credit is one Canadian dollar.
CREDIT_CURRENCY = "CAD"
DEFAULT_PRICE_CURRENCY = "USD"
DEFAULT_FX_MAX_AGE_MINUTES = 90
MAX_FX_MARGIN_PERCENT = Decimal("10")
# Past this age a rate is no longer applied to new calls: they are refused until a refresh lands.
DEFAULT_FX_REFUSE_AFTER_HOURS = 24
MAX_FX_REFUSE_AFTER_HOURS = 720
# A fetched rate that moves more than this from the stored one is not stored without an operator's say-so.
DEFAULT_FX_MAX_CHANGE_PERCENT = Decimal("5")
MAX_FX_MAX_CHANGE_PERCENT = Decimal("50")
FX_FALLBACK_BANK_OF_CANADA = "bank_of_canada"
FX_FALLBACKS = (FX_FALLBACK_BANK_OF_CANADA, "none")
# Credits at or below which owners and admins are told the balance is low, unless their organization sets its own.
DEFAULT_LOW_BALANCE_THRESHOLD = Decimal("5")
MAX_OPERATOR_ALERT_EMAILS = 10
_EMAIL = re.compile(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$")
# The Stripe API version the FX Quotes call pins. FX Quotes is a preview API, so
# only a preview version serves it; confirm the current one before changing this.
DEFAULT_FX_STRIPE_API_VERSION = "2026-11-18.preview"
_CURRENCY = re.compile(r"^[A-Z]{3}$")
DEFAULT_PURCHASE_PRESETS = (Decimal("10"), Decimal("20"), Decimal("50"))
DEFAULT_PURCHASE_MIN = Decimal("5")
DEFAULT_PURCHASE_MAX = Decimal("500")
# The stable Stripe API version every call but FX Quotes pins, so an account
# upgrade in the Stripe Dashboard never changes a response shape under us.
DEFAULT_STRIPE_API_VERSION = "2026-06-24.dahlia"
# Stripe's smallest charge in CAD.
STRIPE_MIN_CAD = Decimal("0.50")
# What a purchase's service fee assumes Stripe keeps: the card rate for a card issued outside
# Canada (2.9% + 0.8%) plus Stripe Tax on Checkout (0.5%), all charged on the total, tax
# included, and a fixed amount per payment: C$0.30 for the card and C$0.07 for Radar, which
# screens every card payment for fraud.
DEFAULT_STRIPE_FEE_PERCENT = Decimal("4.2")
STRIPE_CARD_FEE_FIXED_CAD = Decimal("0.30")
STRIPE_RADAR_FEE_CAD = Decimal("0.07")
DEFAULT_STRIPE_FEE_FIXED_CAD = STRIPE_CARD_FEE_FIXED_CAD + STRIPE_RADAR_FEE_CAD
MAX_STRIPE_FEE_PERCENT = Decimal("20")
MAX_STRIPE_FEE_FIXED_CAD = Decimal("5")
# Keeps a defaulted expiry within the one year an explicit one is allowed.
MAX_FREE_CREDIT_EXPIRY_DAYS = 365


@dataclass(frozen=True)
class PurchaseTier:
    """One step of the purchase-limit ladder, in credits (CAD)."""

    settled: Decimal
    """The settled purchases an organization needs to reach this tier."""
    per_purchase: Decimal
    """The most one checkout may buy."""
    window: Decimal
    """The most the organization may buy in the rolling window."""


# Placeholders, to be reviewed and tested: see overlays/docs/purchase-limits-plan.md.
DEFAULT_PURCHASE_TIERS = (
    PurchaseTier(settled=Decimal("0"), per_purchase=Decimal("20"), window=Decimal("40")),
    PurchaseTier(settled=Decimal("20"), per_purchase=Decimal("80"), window=Decimal("200")),
    PurchaseTier(settled=Decimal("120"), per_purchase=Decimal("200"), window=Decimal("800")),
    PurchaseTier(settled=Decimal("600"), per_purchase=Decimal("800"), window=Decimal("4000")),
)
MAX_PURCHASE_TIERS = 10
DEFAULT_PURCHASE_SETTLE_DAYS = 14
DEFAULT_PURCHASE_WINDOW_DAYS = 30
MAX_PURCHASE_LIMIT_DAYS = 365

SERVICE = "service"
SERVICE_PREVIOUS = "service_previous"
MASTER = "master"


@dataclass(frozen=True)
class BillingSettings:
    """What the overlay reads from its environment."""

    service_tokens: tuple[tuple[str, str], ...]
    """Each accepted billing service token, with the principal it authenticates as."""
    oauth_client_id: str | None
    """The registered OAuth app whose keys may read billing, or ``None`` for none."""
    concurrency_limit: int
    min_available: Decimal
    """Credits (CAD) below which deployment-paid requests are refused."""
    max_grant: Decimal
    """The largest single grant or reversal, in credits (CAD)."""
    free_credit_default_expiry_days: int
    signup_grant_credits: Decimal = Decimal("0")
    """Free credits (CAD) granted to the organization a new signup founds; zero grants nothing."""
    signup_claim_key: str | None = None
    """Secret keying the HMAC that claims a signup address in ``nr_signup_grants``. Required once
    the grant is positive, and must never rotate: each rotation makes every stored claim
    unmatchable, which silently re-arms the grant for every past address."""
    stripe_secret_key: str | None = None
    """Stripe API key, or ``None`` when Stripe is not configured (no FX refresh, no purchases)."""
    fx_stripe_api_version: str = DEFAULT_FX_STRIPE_API_VERSION
    fx_margin_percent: Decimal = Decimal("0")
    """Added to Stripe's base rate before a rate is applied; shown to customers when non-zero."""
    fx_max_age_minutes: int = DEFAULT_FX_MAX_AGE_MINUTES
    """Past this age the newest rate is still applied, but reported stale."""
    fx_refuse_after_hours: int = DEFAULT_FX_REFUSE_AFTER_HOURS
    """Past this age the newest rate is not applied to new calls; a call already served is still charged at it."""
    fx_max_change_percent: Decimal = DEFAULT_FX_MAX_CHANGE_PERCENT
    """A refreshed base rate that moves more than this from the stored one is refused unless accepted."""
    fx_fallback: str = FX_FALLBACK_BANK_OF_CANADA
    """Where a refresh turns when Stripe fails or its rate is refused: ``bank_of_canada`` or ``none``."""
    price_currency_default: str = DEFAULT_PRICE_CURRENCY
    """The currency a provider instance's prices are in when no row in ``nr_price_currencies`` names one."""
    tool_price_currency: str = DEFAULT_PRICE_CURRENCY
    """The currency gateway-run tools (web search and the like) are priced in."""
    billing_url: str | None = None
    """Where a customer adds funds; given to a refused request as its action link."""
    purchase_presets: tuple[Decimal, ...] = DEFAULT_PURCHASE_PRESETS
    """The credit purchases the dashboard offers as one-click amounts, in CAD."""
    purchase_min: Decimal = DEFAULT_PURCHASE_MIN
    purchase_max: Decimal = DEFAULT_PURCHASE_MAX
    """The most any one checkout may buy, a ceiling above every organization's purchase limit."""
    purchase_tiers: tuple[PurchaseTier, ...] = DEFAULT_PURCHASE_TIERS
    """The purchase-limit ladder, lowest first; the first tier is where every organization starts."""
    purchase_settle_days: int = DEFAULT_PURCHASE_SETTLE_DAYS
    """How old a purchase must be before it counts towards a higher tier."""
    purchase_window_days: int = DEFAULT_PURCHASE_WINDOW_DAYS
    """The rolling window an organization's purchase total is counted over."""
    stripe_api_version: str = DEFAULT_STRIPE_API_VERSION
    stripe_webhook_secrets: tuple[str, ...] = ()
    """Each accepted webhook signing secret: the current one, then the previous during rotation."""
    stripe_purchases_switch: bool = False
    """Whether purchases are switched on; they also need the key and a webhook secret."""
    stripe_automatic_tax: bool = True
    stripe_invoice_creation: bool = False
    """Whether Checkout issues a Stripe invoice for each purchase, which Stripe bills for; the receipt is free."""
    stripe_fee_percent: Decimal = DEFAULT_STRIPE_FEE_PERCENT
    """The share of a payment's total, tax included, the service fee assumes Stripe keeps."""
    stripe_fee_fixed: Decimal = DEFAULT_STRIPE_FEE_FIXED_CAD
    """The fixed amount per payment, in CAD, the service fee assumes Stripe keeps: the card fee plus Radar's."""
    stripe_tax_code: str | None = None
    """The Stripe product tax code for credits, or ``None`` for the account's default."""
    low_balance_default: Decimal = DEFAULT_LOW_BALANCE_THRESHOLD
    """The low-balance threshold, in credits, of an organization that has not set its own."""
    operator_alert_emails: tuple[str, ...] = ()
    """Where billing alerts for the operator go: payments not credited, disputes, fraud warnings, drift, FX
    fallback, stale rates."""
    purchase_limit_alerts: bool = True
    """Alert the operator when a purchase fills an organization's window, once per window period."""

    @property
    def stripe_livemode(self) -> bool:
        """Whether the key is a live one; every Stripe object the overlay acts on must match."""
        return self.stripe_secret_key is not None and self.stripe_secret_key.startswith(("sk_live_", "rk_live_"))

    @property
    def purchases_enabled(self) -> bool:
        return self.stripe_purchases_switch and self.stripe_secret_key is not None and bool(self.stripe_webhook_secrets)

    def __repr__(self) -> str:
        # Never render the tokens or keys, wherever a settings object ends up printed.
        return (
            f"BillingSettings(service_tokens=<{len(self.service_tokens)} hidden>, "
            f"oauth_client_id={self.oauth_client_id!r}, concurrency_limit={self.concurrency_limit}, "
            f"min_available={self.min_available}, max_grant={self.max_grant}, "
            f"free_credit_default_expiry_days={self.free_credit_default_expiry_days}, "
            f"signup_grant_credits={self.signup_grant_credits}, "
            f"signup_claim_key={'<hidden>' if self.signup_claim_key else None}, "
            f"stripe_secret_key={'<hidden>' if self.stripe_secret_key else None}, "
            f"fx_stripe_api_version={self.fx_stripe_api_version!r}, fx_margin_percent={self.fx_margin_percent}, "
            f"fx_max_age_minutes={self.fx_max_age_minutes}, fx_refuse_after_hours={self.fx_refuse_after_hours}, "
            f"fx_max_change_percent={self.fx_max_change_percent}, fx_fallback={self.fx_fallback!r}, "
            f"price_currency_default={self.price_currency_default!r}, "
            f"tool_price_currency={self.tool_price_currency!r}, billing_url={self.billing_url!r}, "
            f"purchase_presets={tuple(str(p) for p in self.purchase_presets)}, purchase_min={self.purchase_min}, "
            f"purchase_max={self.purchase_max}, purchase_tiers={len(self.purchase_tiers)}, "
            f"purchase_settle_days={self.purchase_settle_days}, purchase_window_days={self.purchase_window_days}, "
            f"stripe_api_version={self.stripe_api_version!r}, "
            f"stripe_webhook_secrets=<{len(self.stripe_webhook_secrets)} hidden>, "
            f"stripe_purchases_switch={self.stripe_purchases_switch}, "
            f"stripe_automatic_tax={self.stripe_automatic_tax}, "
            f"stripe_invoice_creation={self.stripe_invoice_creation}, stripe_tax_code={self.stripe_tax_code!r}, "
            f"stripe_fee_percent={self.stripe_fee_percent}, stripe_fee_fixed={self.stripe_fee_fixed}, "
            f"low_balance_default={self.low_balance_default}, "
            f"operator_alert_emails=<{len(self.operator_alert_emails)} addresses>, "
            f"purchase_limit_alerts={self.purchase_limit_alerts})"
        )


def _decimal(environ: Mapping[str, str], name: str, default: Decimal) -> Decimal:
    raw = environ.get(name, "").strip()
    if not raw:
        return _money(default)
    try:
        return _money(Decimal(raw))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite decimal") from exc


def _aliased(environ: Mapping[str, str], name: str, legacy: str) -> str:
    """The variable a setting is read from: ``name`` when set, else its legacy ``_USD`` spelling."""
    return name if environ.get(name, "").strip() or not environ.get(legacy, "").strip() else legacy


def _currency(environ: Mapping[str, str], name: str, default: str) -> str:
    value = environ.get(name, "").strip().upper() or default
    if not _CURRENCY.fullmatch(value):
        raise ValueError(f"{name} must be a three-letter ISO 4217 currency code")
    return value


def _positive_int(environ: Mapping[str, str], name: str, default: int, maximum: int) -> int:
    raw = environ.get(name, "").strip()
    error = f"{name} must be a whole number between 1 and {maximum}"
    try:
        value = int(raw) if raw else default
    except ValueError as exc:
        raise ValueError(error) from exc
    if not 1 <= value <= maximum:
        raise ValueError(error)
    return value


def _presets(environ: Mapping[str, str], name: str, minimum: Decimal, maximum: Decimal) -> tuple[Decimal, ...]:
    raw = environ.get(name, "").strip()
    error = f"{name} must be a comma-separated list of whole-dollar amounts within the purchase minimum and maximum"
    values: tuple[Decimal, ...]
    if not raw:
        values = DEFAULT_PURCHASE_PRESETS
    else:
        try:
            values = tuple(_money(Decimal(part.strip())) for part in raw.split(","))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(error) from exc
    presets = tuple(sorted({_money(value) for value in values}))
    if not presets or any(not minimum <= value <= maximum or value != value.to_integral_value() for value in presets):
        raise ValueError(error)
    return presets


def _purchase_tiers(environ: Mapping[str, str], name: str) -> tuple[PurchaseTier, ...]:
    """The tier ladder: the default, or a JSON list of ``{"settled", "per_purchase", "window"}`` objects."""
    raw = environ.get(name, "").strip()
    error = (
        f"{name} must be a JSON list of up to {MAX_PURCHASE_TIERS} objects with settled, per_purchase and window "
        "amounts (settled to the cent, per_purchase and window in whole dollars, per_purchase at least 1). "
        "The first tier starts at "
        "settled 0, each tier needs more settled purchases than the "
        "one before and allows at least as much, and a tier's per_purchase must not be above its window"
    )
    tiers: tuple[PurchaseTier, ...]
    if not raw:
        tiers = DEFAULT_PURCHASE_TIERS
    else:
        try:
            parsed = json.loads(raw)
            if not isinstance(parsed, list) or not all(
                isinstance(item, dict) and set(item) == {"settled", "per_purchase", "window"} for item in parsed
            ):
                raise ValueError(error)
            tiers = tuple(
                PurchaseTier(
                    settled=Decimal(str(item["settled"])),
                    per_purchase=Decimal(str(item["per_purchase"])),
                    window=Decimal(str(item["window"])),
                )
                for item in parsed
            )
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(error) from exc
    amounts = [amount for tier in tiers for amount in (tier.settled, tier.per_purchase, tier.window)]
    if (
        not 1 <= len(tiers) <= MAX_PURCHASE_TIERS
        # Finite and within range before anything rounds them: quantize raises on a value too long.
        or not all(amount.is_finite() and 0 <= amount <= MONEY_MAX for amount in amounts)
        or not all(amount == amount.quantize(Decimal("0.01")) for amount in amounts)
        # Purchases are whole numbers of credits, so a limit with cents could never be bought up to.
        or not all(
            amount == amount.to_integral_value() for tier in tiers for amount in (tier.per_purchase, tier.window)
        )
        or any(tier.per_purchase < 1 for tier in tiers)
        or tiers[0].settled != 0
        or any(tier.per_purchase > tier.window for tier in tiers)
        or any(
            later.settled <= earlier.settled
            or later.per_purchase < earlier.per_purchase
            or later.window < earlier.window
            for earlier, later in zip(tiers, tiers[1:], strict=False)
        )
    ):
        raise ValueError(error)
    return tuple(
        PurchaseTier(settled=_money(tier.settled), per_purchase=_money(tier.per_purchase), window=_money(tier.window))
        for tier in tiers
    )


def _flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    raw = environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _webhook_secret(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    if not value:
        return None
    if not value.startswith("whsec_"):
        raise ValueError(f"{name} must be a Stripe webhook signing secret (whsec_...)")
    return value


def _token(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    if not value:
        return None
    if len(value) < MIN_SERVICE_TOKEN_LENGTH:
        raise ValueError(f"{name} must be at least {MIN_SERVICE_TOKEN_LENGTH} characters")
    return value


def load_settings(environ: Mapping[str, str] | None = None) -> BillingSettings:
    """Read and validate the overlay's environment.

    Raises:
        ValueError: a variable is missing or malformed. The message names the
            variable and never its value.

    """
    env = os.environ if environ is None else environ

    current = _token(env, "NORTHROUTER_BILLING_SERVICE_TOKEN")
    if current is None:
        raise ValueError("NORTHROUTER_BILLING_SERVICE_TOKEN must be set")
    previous = _token(env, "NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS")
    if previous is not None and previous == current:
        raise ValueError(
            "NORTHROUTER_BILLING_SERVICE_TOKEN_PREVIOUS must differ from NORTHROUTER_BILLING_SERVICE_TOKEN"
        )
    tokens = ((SERVICE, current),) + (((SERVICE_PREVIOUS, previous),) if previous is not None else ())

    raw_limit = env.get("NORTHROUTER_ORG_CONCURRENCY_LIMIT", "").strip()
    try:
        limit = int(raw_limit) if raw_limit else DEFAULT_CONCURRENCY_LIMIT
    except ValueError as exc:
        raise ValueError("NORTHROUTER_ORG_CONCURRENCY_LIMIT must be a positive integer") from exc
    if limit < 1:
        raise ValueError("NORTHROUTER_ORG_CONCURRENCY_LIMIT must be a positive integer")

    # Balances are CAD credits; the _USD spellings predate that and are still read.
    minimum_name = _aliased(env, "NORTHROUTER_MIN_AVAILABLE", "NORTHROUTER_MIN_AVAILABLE_USD")
    minimum = _decimal(env, minimum_name, DEFAULT_MIN_AVAILABLE)
    if minimum < 0:
        raise ValueError(f"{minimum_name} must not be negative")

    max_grant_name = _aliased(env, "NORTHROUTER_MAX_GRANT", "NORTHROUTER_MAX_GRANT_USD")
    max_grant = _decimal(env, max_grant_name, DEFAULT_MAX_GRANT)
    if max_grant <= 0 or max_grant > MONEY_MAX:
        raise ValueError(f"{max_grant_name} must be positive and at most {MONEY_MAX}")

    expiry_error = f"NORTHROUTER_FREE_CREDIT_DEFAULT_EXPIRY_DAYS must be between 1 and {MAX_FREE_CREDIT_EXPIRY_DAYS}"
    raw_expiry_days = env.get("NORTHROUTER_FREE_CREDIT_DEFAULT_EXPIRY_DAYS", "").strip()
    try:
        expiry_days = int(raw_expiry_days) if raw_expiry_days else DEFAULT_FREE_CREDIT_EXPIRY_DAYS
    except ValueError as exc:
        raise ValueError(expiry_error) from exc
    if not 1 <= expiry_days <= MAX_FREE_CREDIT_EXPIRY_DAYS:
        raise ValueError(expiry_error)

    signup_grant = _decimal(env, "NORTHROUTER_SIGNUP_GRANT_CREDITS", DEFAULT_SIGNUP_GRANT_CREDITS)
    if signup_grant < 0 or signup_grant > max_grant:
        raise ValueError(f"NORTHROUTER_SIGNUP_GRANT_CREDITS must be between 0 and {max_grant_name}")
    signup_claim_key = env.get("NORTHROUTER_SIGNUP_CLAIM_KEY", "").strip() or None
    if signup_grant > 0 and signup_claim_key is None:
        raise ValueError(
            "NORTHROUTER_SIGNUP_CLAIM_KEY is required when NORTHROUTER_SIGNUP_GRANT_CREDITS is positive: "
            "it keys the HMAC that claims each signup address, and it must never rotate"
        )
    if signup_claim_key is not None and len(signup_claim_key) < 32:
        raise ValueError("NORTHROUTER_SIGNUP_CLAIM_KEY must be at least 32 characters")

    stripe_key = env.get("NORTHROUTER_STRIPE_SECRET_KEY", "").strip() or None
    if stripe_key is not None and not stripe_key.startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_")):
        raise ValueError("NORTHROUTER_STRIPE_SECRET_KEY must be a Stripe secret or restricted key")
    api_version = env.get("NORTHROUTER_FX_STRIPE_API_VERSION", "").strip() or DEFAULT_FX_STRIPE_API_VERSION

    margin = _decimal(env, "NORTHROUTER_FX_MARGIN_PERCENT", Decimal("0"))
    if not Decimal("0") <= margin <= MAX_FX_MARGIN_PERCENT:
        raise ValueError(f"NORTHROUTER_FX_MARGIN_PERCENT must be between 0 and {MAX_FX_MARGIN_PERCENT}")

    max_age_minutes = _positive_int(env, "NORTHROUTER_FX_MAX_AGE_MINUTES", DEFAULT_FX_MAX_AGE_MINUTES, 10080)
    refuse_after_hours = _positive_int(
        env, "NORTHROUTER_FX_REFUSE_AFTER_HOURS", DEFAULT_FX_REFUSE_AFTER_HOURS, MAX_FX_REFUSE_AFTER_HOURS
    )
    if refuse_after_hours * 60 <= max_age_minutes:
        raise ValueError("NORTHROUTER_FX_REFUSE_AFTER_HOURS must be longer than NORTHROUTER_FX_MAX_AGE_MINUTES")
    max_change = _decimal(env, "NORTHROUTER_FX_MAX_CHANGE_PERCENT", DEFAULT_FX_MAX_CHANGE_PERCENT)
    if not Decimal("0") < max_change <= MAX_FX_MAX_CHANGE_PERCENT:
        raise ValueError(f"NORTHROUTER_FX_MAX_CHANGE_PERCENT must be above 0 and at most {MAX_FX_MAX_CHANGE_PERCENT}")
    fallback = env.get("NORTHROUTER_FX_FALLBACK", "").strip().lower() or FX_FALLBACK_BANK_OF_CANADA
    if fallback not in FX_FALLBACKS:
        raise ValueError(f"NORTHROUTER_FX_FALLBACK must be one of {', '.join(FX_FALLBACKS)}")

    billing_url = env.get("NORTHROUTER_BILLING_URL", "").strip() or None
    if billing_url is not None and not billing_url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise ValueError("NORTHROUTER_BILLING_URL must be an https:// URL")

    purchase_min = _decimal(env, "NORTHROUTER_STRIPE_MIN_PURCHASE_CAD", DEFAULT_PURCHASE_MIN)
    # A ceiling above every organization's purchase limit, an operator's override included.
    purchase_max = _decimal(env, "NORTHROUTER_STRIPE_MAX_PURCHASE_CAD", DEFAULT_PURCHASE_MAX)
    if purchase_min < STRIPE_MIN_CAD:
        raise ValueError(f"NORTHROUTER_STRIPE_MIN_PURCHASE_CAD must be at least {STRIPE_MIN_CAD}")
    if purchase_max < purchase_min:
        raise ValueError("NORTHROUTER_STRIPE_MAX_PURCHASE_CAD must not be below NORTHROUTER_STRIPE_MIN_PURCHASE_CAD")
    # Purchases are whole numbers of credits.
    for name, bound in (
        ("NORTHROUTER_STRIPE_MIN_PURCHASE_CAD", purchase_min),
        ("NORTHROUTER_STRIPE_MAX_PURCHASE_CAD", purchase_max),
    ):
        if bound != bound.to_integral_value():
            raise ValueError(f"{name} must be a whole number of dollars")
    presets = _presets(env, "NORTHROUTER_STRIPE_PRESETS_CAD", purchase_min, purchase_max)

    webhook_secret = _webhook_secret(env, "NORTHROUTER_STRIPE_WEBHOOK_SECRET")
    previous_webhook_secret = _webhook_secret(env, "NORTHROUTER_STRIPE_WEBHOOK_SECRET_PREVIOUS")
    if previous_webhook_secret is not None and webhook_secret is None:
        raise ValueError("NORTHROUTER_STRIPE_WEBHOOK_SECRET_PREVIOUS needs NORTHROUTER_STRIPE_WEBHOOK_SECRET")
    if webhook_secret is not None and stripe_key is None:
        raise ValueError("NORTHROUTER_STRIPE_WEBHOOK_SECRET needs NORTHROUTER_STRIPE_SECRET_KEY")
    webhook_secrets = tuple(secret for secret in (webhook_secret, previous_webhook_secret) if secret is not None)
    purchases_switch = _flag(env, "NORTHROUTER_STRIPE_PURCHASES_ENABLED", False)
    if purchases_switch and (stripe_key is None or not webhook_secrets):
        raise ValueError(
            "NORTHROUTER_STRIPE_PURCHASES_ENABLED needs NORTHROUTER_STRIPE_SECRET_KEY and "
            "NORTHROUTER_STRIPE_WEBHOOK_SECRET"
        )
    # Checkout refuses an amount above the max grant, so a larger purchase maximum would offer
    # amounts and presets that are always refused.
    if purchases_switch and purchase_max > max_grant:
        raise ValueError(f"NORTHROUTER_STRIPE_MAX_PURCHASE_CAD must not be above {max_grant_name}")
    purchase_tiers = _purchase_tiers(env, "NORTHROUTER_PURCHASE_TIERS")
    if purchases_switch and purchase_tiers[0].per_purchase < purchase_min:
        # A new organization could never buy anything.
        raise ValueError(
            "NORTHROUTER_PURCHASE_TIERS: the first tier's per_purchase must not be below "
            "NORTHROUTER_STRIPE_MIN_PURCHASE_CAD"
        )
    settle_days = _positive_int(
        env, "NORTHROUTER_PURCHASE_SETTLE_DAYS", DEFAULT_PURCHASE_SETTLE_DAYS, MAX_PURCHASE_LIMIT_DAYS
    )
    window_days = _positive_int(
        env, "NORTHROUTER_PURCHASE_WINDOW_DAYS", DEFAULT_PURCHASE_WINDOW_DAYS, MAX_PURCHASE_LIMIT_DAYS
    )
    # Then the first tier's window total is the most a new organization can buy before anything settles.
    if window_days < settle_days:
        raise ValueError("NORTHROUTER_PURCHASE_WINDOW_DAYS must not be shorter than NORTHROUTER_PURCHASE_SETTLE_DAYS")
    fee_percent = _decimal(env, "NORTHROUTER_STRIPE_FEE_PERCENT", DEFAULT_STRIPE_FEE_PERCENT)
    if not Decimal("0") <= fee_percent <= MAX_STRIPE_FEE_PERCENT:
        raise ValueError(f"NORTHROUTER_STRIPE_FEE_PERCENT must be between 0 and {MAX_STRIPE_FEE_PERCENT}")
    fee_fixed = _decimal(env, "NORTHROUTER_STRIPE_FEE_FIXED_CAD", DEFAULT_STRIPE_FEE_FIXED_CAD)
    if not Decimal("0") <= fee_fixed <= MAX_STRIPE_FEE_FIXED_CAD or fee_fixed != fee_fixed.quantize(Decimal("0.01")):
        raise ValueError(
            f"NORTHROUTER_STRIPE_FEE_FIXED_CAD must be between 0 and {MAX_STRIPE_FEE_FIXED_CAD}, to the cent"
        )
    tax_code = env.get("NORTHROUTER_STRIPE_TAX_CODE", "").strip() or None
    if tax_code is not None and not re.fullmatch(r"txcd_\d{8}", tax_code):
        raise ValueError("NORTHROUTER_STRIPE_TAX_CODE must be a Stripe tax code (txcd_ and eight digits)")

    low_balance_default = _decimal(env, "NORTHROUTER_LOW_BALANCE_DEFAULT", DEFAULT_LOW_BALANCE_THRESHOLD)
    if low_balance_default < 0 or low_balance_default > MONEY_MAX:
        raise ValueError("NORTHROUTER_LOW_BALANCE_DEFAULT must not be negative")
    alert_emails = tuple(
        dict.fromkeys(
            address.strip().lower()
            for address in env.get("NORTHROUTER_OPERATOR_ALERT_EMAILS", "").split(",")
            if address.strip()
        )
    )
    if len(alert_emails) > MAX_OPERATOR_ALERT_EMAILS or not all(_EMAIL.match(address) for address in alert_emails):
        raise ValueError(
            f"NORTHROUTER_OPERATOR_ALERT_EMAILS must be up to {MAX_OPERATOR_ALERT_EMAILS} "
            "comma-separated email addresses"
        )

    client_id = env.get("NORTHROUTER_BILLING_OAUTH_CLIENT_ID", "").strip() or None
    return BillingSettings(
        service_tokens=tokens,
        oauth_client_id=client_id,
        concurrency_limit=limit,
        min_available=minimum,
        max_grant=max_grant,
        free_credit_default_expiry_days=expiry_days,
        signup_grant_credits=signup_grant,
        signup_claim_key=signup_claim_key,
        stripe_secret_key=stripe_key,
        fx_stripe_api_version=api_version,
        fx_margin_percent=margin,
        fx_max_age_minutes=max_age_minutes,
        fx_refuse_after_hours=refuse_after_hours,
        fx_max_change_percent=max_change,
        fx_fallback=fallback,
        price_currency_default=_currency(env, "NORTHROUTER_PRICE_CURRENCY_DEFAULT", DEFAULT_PRICE_CURRENCY),
        tool_price_currency=_currency(env, "NORTHROUTER_TOOL_PRICE_CURRENCY", DEFAULT_PRICE_CURRENCY),
        billing_url=billing_url,
        purchase_presets=presets,
        purchase_min=purchase_min,
        purchase_max=purchase_max,
        purchase_tiers=purchase_tiers,
        purchase_settle_days=settle_days,
        purchase_window_days=window_days,
        stripe_api_version=env.get("NORTHROUTER_STRIPE_API_VERSION", "").strip() or DEFAULT_STRIPE_API_VERSION,
        stripe_webhook_secrets=webhook_secrets,
        stripe_purchases_switch=purchases_switch,
        stripe_automatic_tax=_flag(env, "NORTHROUTER_STRIPE_AUTOMATIC_TAX", True),
        stripe_invoice_creation=_flag(env, "NORTHROUTER_STRIPE_INVOICE_CREATION", False),
        stripe_fee_percent=fee_percent,
        stripe_fee_fixed=fee_fixed,
        stripe_tax_code=tax_code,
        low_balance_default=low_balance_default,
        operator_alert_emails=alert_emails,
        purchase_limit_alerts=_flag(env, "NORTHROUTER_PURCHASE_LIMIT_ALERTS", True),
    )


_current: BillingSettings | None = None


def configure(settings: BillingSettings) -> None:
    """Make ``settings`` what the adapter and routes read."""
    global _current
    _current = settings


def current_settings() -> BillingSettings:
    """The settings the overlay was bound with.

    Raises:
        RuntimeError: the overlay was never bound through ``register``.

    """
    if _current is None:
        raise RuntimeError("NorthRouter billing settings are not configured; bind the overlay through register()")
    return _current
