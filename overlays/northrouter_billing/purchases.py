"""Credit purchases through Stripe Checkout, and what refunds and disputes do to the credits they bought.

Stripe holds the money (payments, tax, refunds, receipts); the overlay holds the
credits. Every function here works in the caller's transaction and never commits:
a webhook commits its event record with the effect, so an effect is never half
applied or applied twice.

Keys, all derived from Stripe object ids so any number of deliveries, confirms
and reconcile passes, in any order, land once:

- ``stripe:cs:{session}``: the purchase grant.
- ``stripe:refund:{refund}`` and ``stripe:refund-failed:{refund}``.
- ``stripe:dispute:{dispute}:withdrawn`` and ``:reinstated``.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.exceptions.organizations_exceptions import OrganizationNotFoundError
from northrouter_billing import fraud_alerts, notifications
from northrouter_billing.adapter import NorthRouterBillingAdapter, _utc, insert_if_absent, lock_org
from northrouter_billing.grants import GrantRejected, apply_grant, apply_status
from northrouter_billing.models import (
    NrGrantEvent,
    NrOrg,
    NrStripeCheckout,
    NrStripeCustomer,
    NrStripePayment,
    _money,
)
from northrouter_billing.purchase_limits import purchase_limit
from northrouter_billing.settings import BillingSettings
from northrouter_billing.stripe_client import StripeClient, StripeError, object_id

logger = logging.getLogger(__name__)

PRINCIPAL = "stripe"
PRODUCT_NAME = "North Router credits"
SERVICE_FEE_NAME = "Service fee"
# The highest sales tax in Canada (HST in New Brunswick, Newfoundland and Labrador, and Prince
# Edward Island). Stripe's percentage is charged on the tax too, and Checkout works out the tax
# only once the customer gives an address, so the fee assumes the most it could be.
SALES_TAX_ALLOWANCE_PERCENT = Decimal("15")
# Stripe rounds its card fee and its Stripe Tax fee to the cent separately, so together they can
# come to a cent more than the formula's one percentage. A cent more on every fee covers that.
SERVICE_FEE_ROUNDING_CENT = Decimal("0.01")
PURCHASE_REASON = "Credit purchase (Stripe)"
# A purchase's credits land under this grant key followed by its Checkout Session id.
PURCHASE_GRANT_PREFIX = "stripe:cs:"
REFUND_REASON = "Refund (Stripe)"
REFUND_FAILED_REASON = "Refund did not go through: credits restored"
DISPUTE_REASON = "Payment disputed: credits removed"
DISPUTE_REINSTATED_REASON = "Dispute closed in your favour: credits restored"
# Stripe requires a Checkout Session to live at least 30 minutes.
CHECKOUT_LIFETIME = timedelta(minutes=31)
# A repeat request is not handed a session about to expire under the customer.
CHECKOUT_REUSE_MARGIN = timedelta(minutes=2)
CHECKOUT_DIFFERENT_AMOUNT = "This purchase was already started with a different amount. Start a new purchase."
CHECKOUT_ALREADY_PAID = "This purchase is already paid. Start a new purchase to buy more credits."
CHECKOUT_EXPIRED = "This checkout has expired. Start a new purchase."
CHECKOUT_IN_PROGRESS = "This purchase is already being started. Try again in a moment."
CHECKOUT_KEY_REUSED = "This purchase could not be started. Start a new purchase."
CHECKOUTS_PER_USER_PER_HOUR = 10
CHECKOUTS_PER_ORG_PER_HOUR = 30
_CENT = Decimal("0.01")
_ZERO = _money(0)
# What one credit costs before the service fee and tax: purchases are whole numbers of credits.
CREDIT_PRICE = Decimal("1.00")


class PurchaseRefused(Exception):
    """A purchase request the overlay will not send to Stripe; ``status_code`` is the HTTP answer."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class FulfilOutcome:
    """Where a Checkout Session stands after fulfilment was attempted.

    ``status`` is ``paid`` (credited, now or before), ``processing`` (complete,
    payment not settled), ``open``, ``expired`` or ``rejected`` (not something
    the overlay will credit; ``detail`` says why).
    """

    status: str
    credits: Decimal | None = None
    balance_after: Decimal | None = None
    granted: bool = False
    detail: str | None = None


@dataclass(frozen=True)
class PurchaseQuote:
    """What a purchase of ``credits`` charges before tax: the credits plus the service fee."""

    credits: Decimal
    service_fee: Decimal
    subtotal: Decimal

    def view(self) -> dict[str, str]:
        return {
            "credits": f"{self.credits:.2f}",
            "service_fee": f"{self.service_fee:.2f}",
            "subtotal": f"{self.subtotal:.2f}",
        }


def quote_purchase(credits: Decimal, settings: BillingSettings) -> PurchaseQuote:
    """The charge before tax that leaves North Router ``credits`` once Stripe has taken its fees.

    Stripe keeps ``p`` of the total, tax included, plus ``f`` per payment, and the tax is
    passed on, so of a subtotal ``S`` taxed at ``t`` North Router keeps
    ``S(1 + t) - p * S(1 + t) - f - S * t``, which is ``S - p * S(1 + t) - f``. Setting that
    to the credits and solving: ``S = (credits + f) / (1 - p(1 + t))``, rounded up to the
    cent, with ``t`` the highest Canadian sales tax when Stripe Tax is on and 0 when it is off.
    One cent more covers Stripe rounding its two fees separately. With both fee settings at 0
    there is no fee at all.
    """
    credits = _money(credits)
    percent = settings.stripe_fee_percent / 100
    tax = SALES_TAX_ALLOWANCE_PERCENT / 100 if settings.stripe_automatic_tax else Decimal(0)
    exact = (credits + settings.stripe_fee_fixed) / (1 - percent * (1 + tax))
    subtotal = exact.quantize(_CENT, rounding=ROUND_CEILING)
    if subtotal > credits:
        subtotal += SERVICE_FEE_ROUNDING_CENT
    subtotal = _money(subtotal)
    return PurchaseQuote(credits=credits, service_fee=_money(subtotal - credits), subtotal=subtotal)


def to_minor(amount: Decimal) -> int:
    """Credits (CAD) as cents. The caller has already refused anything finer than a cent."""
    return int((amount / _CENT).to_integral_value())


def parse_purchase_amount(raw: str, settings: BillingSettings) -> Decimal:
    """A purchase amount in CAD as the dashboard sent it, checked against the configured bounds."""
    try:
        amount = Decimal(raw.strip())
    except (InvalidOperation, AttributeError) as exc:
        raise PurchaseRefused(422, "amount_cad must be a decimal amount of Canadian dollars") from exc
    if not amount.is_finite() or amount != amount.to_integral_value():
        # Credits are sold one at a time, so Checkout and the receipt can show how many were bought.
        raise PurchaseRefused(422, "amount_cad must be a whole number of Canadian dollars")
    if amount < settings.purchase_min or amount > settings.purchase_max:
        raise PurchaseRefused(
            422, f"amount_cad must be between {settings.purchase_min:.2f} and {settings.purchase_max:.2f}"
        )
    if amount > settings.max_grant:
        raise PurchaseRefused(422, f"amount_cad must be at most {settings.max_grant:.2f}")
    return _money(amount)


def _with_query(url: str, query: str) -> str:
    base, hash_mark, fragment = url.partition("#")
    joined = f"{base}{'&' if '?' in base else '?'}{query}"
    return f"{joined}{hash_mark}{fragment}"


def _advisory_key(name: str) -> int:
    """A PostgreSQL advisory-lock key for ``name``. Two names sharing a key only make their holders take turns."""
    return int.from_bytes(hashlib.sha256(f"nr-checkout:{name}".encode()).digest()[:8], "big", signed=True)


async def lock_checkouts(db: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Make checkout starts by one person, or in one organization, run one at a time until the transaction ends.

    The hourly limits count checkout rows, and a start writes its row only after its Stripe
    calls, so without this two starts at once could each count the same total and both pass.

    These are PostgreSQL advisory locks that only checkout starts take. Holds, charges, grants,
    the webhook and reconcile never take them, so a checkout waiting on Stripe never makes an
    inference call wait. In particular this is not ``lock_org``, the row lock every hold and
    charge takes. The person's lock is always taken before the organization's, so two starts
    cannot deadlock. SQLite has no advisory locks; there the limits stay approximate.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    for name in (f"user:{user_id}", f"org:{org_id}"):
        await db.execute(select(func.pg_advisory_xact_lock(_advisory_key(name))))


async def check_rate_limits(db: AsyncSession, org: NrOrg, user_id: uuid.UUID, now: datetime) -> None:
    """Refuse a checkout past the hourly limits. Call under ``lock_checkouts``, so the counts are exact."""
    since = now - timedelta(hours=1)
    by_user = await db.scalar(
        select(func.count())
        .select_from(NrStripeCheckout)
        .where(NrStripeCheckout.user_id == user_id, NrStripeCheckout.created_at >= since)
    )
    by_org = await db.scalar(
        select(func.count())
        .select_from(NrStripeCheckout)
        .where(NrStripeCheckout.org_id == org.id, NrStripeCheckout.created_at >= since)
    )
    if (by_user or 0) >= CHECKOUTS_PER_USER_PER_HOUR or (by_org or 0) >= CHECKOUTS_PER_ORG_PER_HOUR:
        raise PurchaseRefused(429, "Too many purchases started in the last hour. Try again later.")


async def check_purchase_limit(
    db: AsyncSession,
    client: StripeClient,
    settings: BillingSettings,
    org: NrOrg,
    user_id: uuid.UUID,
    amount: Decimal,
    now: datetime,
    expired: list[str] | None = None,
) -> None:
    """Refuse a checkout above the organization's purchase limits.

    The person's own open checkouts count until they expire. When the amount fits only without
    them, they are expired on Stripe first: someone who backed out of a checkout and starts again
    is not held up by the checkout they left. Call under ``lock_checkouts``, so checkouts started
    at the same time see each other. ``expired`` collects the sessions Stripe expired.
    """
    limit = await purchase_limit(db, settings, org, now)
    if amount <= limit.max_purchase:
        return
    without_own = await purchase_limit(db, settings, org, now, releasing=user_id)
    if amount > without_own.max_purchase:
        # The same sentence /me/config's limit leads the dashboard to, which also leaves them out.
        raise PurchaseRefused(422, without_own.refusal(amount, settings.purchase_min))
    await expire_open_checkouts(db, client, settings, org_id=org.id, user_id=user_id, now=now, expired=expired)
    limit = await purchase_limit(db, settings, org, now)
    if amount > limit.max_purchase:
        # Stripe did not expire one of them: it may be being paid right now.
        raise PurchaseRefused(422, limit.refusal(amount, settings.purchase_min))


async def expire_open_checkouts(
    db: AsyncSession,
    client: StripeClient,
    settings: BillingSettings,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    now: datetime,
    expired: list[str] | None = None,
) -> None:
    """Expire on Stripe the person's unpaid checkouts in the organization, so they stop counting.

    A checkout stops counting only once Stripe answers that it has expired; its recorded expiry
    is then set to ``now``. One that Stripe does not expire (paid in the meantime, or Stripe not
    reachable) keeps counting until it is credited or expires on its own. Each session Stripe
    expired is added to ``expired``, so the caller can record it even if its transaction rolls back
    (``record_expired_checkouts``).
    """
    open_checkouts = (
        await db.scalars(
            select(NrStripeCheckout).where(
                NrStripeCheckout.org_id == org_id,
                NrStripeCheckout.user_id == user_id,
                NrStripeCheckout.livemode == settings.stripe_livemode,
                NrStripeCheckout.fulfilled_at.is_(None),
                NrStripeCheckout.expires_at > now,
            )
        )
    ).all()
    for checkout in open_checkouts:
        try:
            session = await client.post(
                f"/v1/checkout/sessions/{checkout.session_id}/expire",
                idempotency_key=f"nr-checkout-expire:{checkout.session_id}",
            )
        except StripeError as exc:
            logger.warning("Stripe did not expire checkout %s: %s", checkout.session_id, exc)
            continue
        if session.get("status") == "expired":
            checkout.expires_at = now
            if expired is not None:
                expired.append(checkout.session_id)
            logger.info("Expired checkout %s, replaced by a new one from the same person", checkout.session_id)


async def record_expired_checkouts(db: AsyncSession, session_ids: list[str], at: datetime) -> None:
    """Record checkouts Stripe has expired, after the transaction that expired them rolled back.

    Without this they would keep counting against the window of everyone else in the organization
    until their own expiry, and a retry under the same key would get back an expired Stripe page.
    Commits.
    """
    if not session_ids:
        return
    await db.execute(
        update(NrStripeCheckout)
        .where(
            NrStripeCheckout.session_id.in_(session_ids),
            NrStripeCheckout.fulfilled_at.is_(None),
            NrStripeCheckout.expires_at > at,
        )
        .values(expires_at=at)
    )
    await db.commit()


async def customer_for(
    db: AsyncSession,
    client: StripeClient,
    settings: BillingSettings,
    *,
    org: NrOrg,
    organization_name: str,
    email: str | None,
) -> str:
    """The organization's Stripe Customer id in the key's mode, created on its first purchase."""
    livemode = settings.stripe_livemode
    found = await db.scalar(
        select(NrStripeCustomer.stripe_customer_id).where(
            NrStripeCustomer.org_id == org.id, NrStripeCustomer.livemode == livemode
        )
    )
    if found is not None:
        return found
    params: dict[str, Any] = {
        "name": organization_name,
        "email": email,
        "metadata": {"organization_id": str(org.otari_org_id)},
    }
    # Stripe replays a keyed create for 24 hours, but refuses the key with other parameters. The
    # email is the caller's and the name can change, so the key carries a digest of both: a retry
    # by the same person gets the same customer, and another admin's first purchase isn't refused.
    # Two people racing may each make one; the row below keeps the first, the other goes unused.
    digest = hashlib.sha256(json.dumps([organization_name, email]).encode()).hexdigest()[:16]
    created = await client.post(
        "/v1/customers",
        params,
        idempotency_key=f"nr-customer:{org.id}:{'live' if livemode else 'test'}:{digest}",
    )
    customer_id = object_id(created)
    if customer_id is None:
        raise PurchaseRefused(502, "Stripe did not return a customer")
    await insert_if_absent(
        db,
        NrStripeCustomer,
        {
            "id": uuid.uuid4(),
            "org_id": org.id,
            "livemode": livemode,
            "stripe_customer_id": customer_id,
            "created_at": datetime.now(UTC),
        },
        ["org_id", "livemode"],
    )
    stored = await db.scalar(
        select(NrStripeCustomer.stripe_customer_id).where(
            NrStripeCustomer.org_id == org.id, NrStripeCustomer.livemode == livemode
        )
    )
    return stored or customer_id


async def create_checkout(
    db: AsyncSession,
    client: StripeClient,
    settings: BillingSettings,
    *,
    org: NrOrg,
    organization_name: str,
    user_id: uuid.UUID,
    email: str | None,
    amount: Decimal,
    client_key: str,
    billing_url: str,
    expired: list[str] | None = None,
) -> dict[str, Any]:
    """Create a Checkout Session for ``amount`` credits and record it. Returns ``{id, url, expires_at}``.

    A repeat under the same ``client_key`` gets the session it already made, without
    asking Stripe again: the parameters include an expiry time, so Stripe would refuse
    the key once the clock has moved on. ``expired`` collects the person's open sessions
    Stripe expired to make room, which the caller records if it rolls back.
    """
    now = datetime.now(UTC)
    quote = quote_purchase(amount, settings)
    credits = quote.credits
    await lock_checkouts(db, org_id=org.id, user_id=user_id)
    existing = await db.scalar(
        select(NrStripeCheckout).where(
            NrStripeCheckout.org_id == org.id,
            NrStripeCheckout.user_id == user_id,
            NrStripeCheckout.client_key == client_key,
        )
    )
    if existing is not None:
        return _reuse_checkout(existing, credits, now)
    await check_rate_limits(db, org, user_id, now)
    await check_purchase_limit(db, client, settings, org, user_id, credits, now, expired)
    customer = await customer_for(db, client, settings, org=org, organization_name=organization_name, email=email)
    metadata = {
        "organization_id": str(org.otari_org_id),
        "user_id": str(user_id),
        "credits": f"{credits:.2f}",
        "service_fee": f"{quote.service_fee:.2f}",
    }
    product: dict[str, Any] = {
        "name": PRODUCT_NAME,
        "description": f"{credits:.0f} credits for {organization_name}.",
    }
    fee_product: dict[str, Any] = {"name": SERVICE_FEE_NAME}
    if settings.stripe_tax_code is not None:
        product["tax_code"] = settings.stripe_tax_code
        fee_product["tax_code"] = settings.stripe_tax_code
    # One line item per credit at $1.00, so Checkout and the receipt read "North Router credits × 80".
    line_items = [_line_item(to_minor(CREDIT_PRICE), product, quantity=int(credits))]
    if quote.service_fee > 0:
        line_items.append(_line_item(to_minor(quote.service_fee), fee_product))
    expires_at = now + CHECKOUT_LIFETIME
    params: dict[str, Any] = {
        "mode": "payment",
        "customer": customer,
        "client_reference_id": str(org.otari_org_id),
        "payment_method_types": ["card"],
        "line_items": line_items,
        "metadata": metadata,
        "payment_intent_data": {"metadata": metadata, "description": PRODUCT_NAME},
        "success_url": _with_query(billing_url, "checkout=success&session_id={CHECKOUT_SESSION_ID}"),
        "cancel_url": _with_query(billing_url, "checkout=cancelled"),
        "expires_at": int(expires_at.timestamp()),
        "billing_address_collection": "required",
        "customer_update": {"address": "auto", "name": "auto"},
    }
    if settings.stripe_automatic_tax:
        params["automatic_tax"] = {"enabled": True}
        params["tax_id_collection"] = {"enabled": True}
    if settings.stripe_invoice_creation:
        params["invoice_creation"] = {
            "enabled": True,
            "invoice_data": {"description": f"{credits:.0f} North Router credits", "metadata": metadata},
        }
    try:
        session = await client.post(
            "/v1/checkout/sessions",
            params,
            # Scoped to the organization and person, so one caller's key can never replay another's session.
            idempotency_key=f"nr-checkout:{org.id}:{user_id}:{client_key}",
        )
    except StripeError as exc:
        if exc.is_idempotency_key_in_use:
            # A request under the same key is still in flight and not yet recorded.
            raise PurchaseRefused(409, CHECKOUT_IN_PROGRESS) from exc
        if exc.is_idempotency_conflict:
            # Stripe made a session under this key, but recording it failed, and this retry's
            # parameters (its expiry time) differ. The key can never succeed now.
            raise PurchaseRefused(409, CHECKOUT_KEY_REUSED) from exc
        raise
    session_id = object_id(session)
    url = session.get("url")
    if session_id is None or not isinstance(url, str):
        raise PurchaseRefused(502, "Stripe did not return a checkout page")
    stripe_expiry = session.get("expires_at")
    expiry = datetime.fromtimestamp(stripe_expiry, UTC) if isinstance(stripe_expiry, int) else expires_at
    await insert_if_absent(
        db,
        NrStripeCheckout,
        {
            "session_id": session_id,
            "org_id": org.id,
            "user_id": user_id,
            "client_key": client_key,
            "credits": credits,
            "amount_minor": to_minor(quote.subtotal),
            "livemode": settings.stripe_livemode,
            "url": url,
            "created_at": now,
            "expires_at": expiry,
        },
        ["session_id"],
    )
    return {"id": session_id, "url": url, "expires_at": expiry.isoformat()}


def _line_item(unit_amount: int, product: dict[str, Any], *, quantity: int = 1) -> dict[str, Any]:
    return {
        "quantity": quantity,
        "price_data": {
            "currency": "cad",
            "unit_amount": unit_amount,
            "tax_behavior": "exclusive",
            "product_data": product,
        },
    }


def _reuse_checkout(checkout: NrStripeCheckout, credits: Decimal, now: datetime) -> dict[str, Any]:
    """The session a repeated key already made, if it is for the same credits and can still be paid."""
    if _money(checkout.credits) != credits:
        raise PurchaseRefused(409, CHECKOUT_DIFFERENT_AMOUNT)
    if checkout.fulfilled_at is not None:
        raise PurchaseRefused(409, CHECKOUT_ALREADY_PAID)
    expiry = _utc(checkout.expires_at)
    if expiry <= now + CHECKOUT_REUSE_MARGIN:
        raise PurchaseRefused(409, CHECKOUT_EXPIRED)
    return {"id": checkout.session_id, "url": checkout.url, "expires_at": expiry.isoformat()}


def _credits_from_metadata(metadata: Mapping[str, Any]) -> Decimal | None:
    raw = metadata.get("credits")
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return _money(value) if value.is_finite() and value > 0 else None


def _fee_from_metadata(metadata: Mapping[str, Any]) -> Decimal | None:
    """The service fee a session charged; a session made before there was one has none."""
    raw = metadata.get("service_fee")
    if raw is None:
        return _ZERO
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return _money(value) if value.is_finite() and value >= 0 else None


def _uuid(value: Any) -> uuid.UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def is_ours(session: Mapping[str, Any]) -> bool:
    """Whether a Checkout Session looks like one this overlay made for a credit purchase.

    A quick filter on the session alone. ``fulfil_session`` also requires the checkout
    this overlay recorded when it made the session.
    """
    metadata = session.get("metadata") or {}
    reference = metadata.get("organization_id") if isinstance(metadata, Mapping) else None
    return isinstance(reference, str) and reference == session.get("client_reference_id")


async def _checkout_problem(
    db: AsyncSession,
    settings: BillingSettings,
    session_id: str,
    organization_id: uuid.UUID | None,
    credits: Decimal,
    subtotal: int,
) -> str | None:
    """Why a paid session does not match the checkout this overlay recorded for it, or ``None`` when it does.

    Any session on the Stripe account can carry our metadata (a Payment Link, or one
    made in the Stripe Dashboard), so only a session this overlay made is credited.
    """
    checkout = await db.get(NrStripeCheckout, session_id)
    if checkout is None:
        return "no checkout was recorded for this session, so North Router did not create it"
    org = await db.get(NrOrg, checkout.org_id)
    if org is None or org.otari_org_id != organization_id:
        return "the session names a different organization from its recorded checkout"
    if _money(checkout.credits) != credits:
        return "the credits do not match its recorded checkout"
    if checkout.amount_minor != subtotal:
        return "the amount charged before tax does not match its recorded checkout"
    if checkout.livemode != settings.stripe_livemode:
        return "the recorded checkout is from the other Stripe mode"
    return None


async def fulfil_session(db: AsyncSession, settings: BillingSettings, session: Mapping[str, Any]) -> FulfilOutcome:
    """Credit a paid Checkout Session once, however often and from wherever it is called.

    ``session`` must come from Stripe's API, not from an event body alone. Anything
    that does not add up (currency, mode, credits against the amount charged) is
    refused, credited nothing, and logged for an operator.
    """
    session_id = object_id(session)
    if session_id is None or session.get("mode") != "payment" or not is_ours(session):
        return FulfilOutcome("rejected", detail="not a North Router credit purchase")
    if bool(session.get("livemode")) != settings.stripe_livemode:
        return FulfilOutcome("rejected", detail="livemode does not match the configured key")
    metadata = session.get("metadata") or {}
    credits = _credits_from_metadata(metadata)
    service_fee = _fee_from_metadata(metadata)
    status = session.get("status")
    if status == "expired":
        return FulfilOutcome("expired", credits=credits)
    if status == "open":
        return FulfilOutcome("open", credits=credits)
    if status != "complete":
        return FulfilOutcome("rejected", credits=credits, detail=f"unexpected session status {status!r}")
    if session.get("payment_status") != "paid":
        return FulfilOutcome("processing", credits=credits)

    organization_id = _uuid(metadata.get("organization_id"))
    subtotal = session.get("amount_subtotal")
    total = session.get("amount_total")
    payment_intent = object_id(session.get("payment_intent"))
    problem: str | None = None
    if str(session.get("currency") or "").lower() != "cad":
        problem = "session currency is not CAD"
    elif credits is None or service_fee is None or organization_id is None:
        problem = "session metadata is incomplete"
    elif (
        not isinstance(subtotal, int)
        or not isinstance(total, int)
        or subtotal != to_minor(credits) + to_minor(service_fee)
    ):
        problem = "credits and service fee in metadata do not match the amount charged before tax"
    # NORTHROUTER_MAX_GRANT is not checked here: the purchase limits were checked when the
    # session was made and the customer has paid, so lowering a limit during checkout
    # must not leave a paid purchase uncredited.
    elif payment_intent is None:
        problem = "paid session has no payment"
    if problem is None and isinstance(subtotal, int) and credits is not None:
        problem = await _checkout_problem(db, settings, session_id, organization_id, credits, subtotal)
    if problem is not None or credits is None or organization_id is None or payment_intent is None:
        logger.error("Stripe checkout %s was not credited: %s", session_id, problem)
        await _alert_not_credited(db, session, problem or "the session does not add up")
        return FulfilOutcome("rejected", credits=credits, detail=problem)
    assert isinstance(total, int) and isinstance(subtotal, int)

    try:
        org = await NorthRouterBillingAdapter(db, settings).ensure_org(organization_id)
    except OrganizationNotFoundError:
        logger.error("Stripe checkout %s names an organization that does not exist", session_id)
        await _alert_not_credited(db, session, "organization does not exist")
        return FulfilOutcome("rejected", credits=credits, detail="organization does not exist")
    await lock_org(db, org.id)
    try:
        result = await apply_grant(
            db,
            organization_id=organization_id,
            amount=credits,
            idempotency_key=f"{PURCHASE_GRANT_PREFIX}{session_id}",
            reason=PURCHASE_REASON,
            principal=PRINCIPAL,
            settings=settings,
            source_ref=payment_intent,
        )
    except GrantRejected as exc:
        logger.error("Stripe checkout %s was not credited: %s", session_id, exc.detail)
        await _alert_not_credited(db, session, exc.detail)
        return FulfilOutcome("rejected", credits=credits, detail=exc.detail)
    fingerprint = fraud_alerts.session_fingerprint(session)
    # Recorded only once the credits are in, so a refund or dispute never reverses credits never granted.
    recorded = await insert_if_absent(
        db,
        NrStripePayment,
        {
            "checkout_session_id": session_id,
            "payment_intent_id": payment_intent,
            "org_id": org.id,
            "purchaser_user_id": _uuid(metadata.get("user_id")),
            "credits_granted": credits,
            "credits_reversed": _ZERO,
            "amount_total_minor": total,
            "amount_subtotal_minor": subtotal,
            "currency": "CAD",
            "livemode": settings.stripe_livemode,
            "disputed": False,
            "card_fingerprint": fingerprint,
            "created_at": datetime.now(UTC),
            "updated_at": datetime.now(UTC),
        },
        ["checkout_session_id"],
    )
    checkout = await db.get(NrStripeCheckout, session_id)
    if checkout is not None and checkout.fulfilled_at is None:
        checkout.fulfilled_at = datetime.now(UTC)
    await db.refresh(org)
    payment = await db.get(NrStripePayment, session_id)
    card_filled = False
    if payment is not None and payment.card_fingerprint is None and fingerprint is not None:
        # Credited earlier from a session read without its charge.
        payment.card_fingerprint = fingerprint
        card_filled = True
    if recorded and payment is not None:
        await _alert_after_purchase(db, settings, org, payment)
    elif card_filled and payment is not None:
        # The card was not known when the purchase was credited, so it was not checked then.
        await fraud_alerts.alert_card_reused(db, payment, org)
    if result["granted"]:
        logger.info("Stripe checkout %s credited %s to organization %s", session_id, credits, organization_id)
        await notifications.enqueue(
            db,
            kind=notifications.CREDITS_ADDED,
            dedupe_key=f"{notifications.CREDITS_ADDED}:{session_id}",
            org_id=org.id,
            payload={"credits": str(credits), "balance": str(_money(org.balance)), "checkout_session": session_id},
        )
    return FulfilOutcome("paid", credits=credits, balance_after=_money(org.balance), granted=bool(result["granted"]))


async def _alert_after_purchase(
    db: AsyncSession, settings: BillingSettings, org: NrOrg, payment: NrStripePayment
) -> None:
    """The operator alerts a newly credited purchase can raise: a card tied to fraud, a full window."""
    await fraud_alerts.alert_card_reused(db, payment, org)
    if settings.purchase_limit_alerts:
        now = datetime.now(UTC)
        # Credited purchases only: an open checkout may be abandoned, and the alert is sent once a period.
        limit = await purchase_limit(db, settings, org, now, count_open_checkouts=False)
        if limit.reached(settings.purchase_min):
            await fraud_alerts.alert_limit_reached(db, org, limit, now)


# What an operator alert about a paid, uncredited purchase tells the operator to do.
NOT_CREDITED_ADVICE = (
    "The customer was charged and has no credits for this purchase.",
    "Fix the cause, then run POST /stripe/reconcile or wait for its next cron run. Reconcile",
    "credits the purchase and records the payment, so a later refund or dispute takes the credits",
    'back. It reads the last 3 days of sessions by default; pass {"since": "..."} to read up to 90.',
    "Do not grant these credits with POST /orgs/{organization_id}/grants. Reconcile would credit",
    "the purchase a second time, and a refund would not take back a manual grant.",
    "If the purchase cannot be credited, refund it in the Stripe Dashboard.",
)


async def _alert_not_credited(db: AsyncSession, session: Mapping[str, Any], problem: str) -> None:
    """Tell the operator a customer paid and got no credits: Stripe is answered 200 and never retries."""
    session_id = object_id(session) or "unknown"
    metadata = session.get("metadata") or {}
    await notifications.alert_operator(
        db,
        key=f"not-credited:{session_id}",
        title="A paid purchase was not credited",
        lines=[
            f"Checkout Session: {session_id}",
            f"PaymentIntent: {object_id(session.get('payment_intent')) or 'none'}",
            f"Organization: {metadata.get('organization_id') if isinstance(metadata, Mapping) else 'unknown'}",
            f"Amount before tax: {session.get('amount_subtotal')} {str(session.get('currency') or '').upper()}",
            f"Why: {problem}",
            "",
            *NOT_CREDITED_ADVICE,
        ],
    )


async def payment_for(
    db: AsyncSession, client: StripeClient, settings: BillingSettings, payment_intent: str
) -> NrStripePayment | None:
    """The credited payment behind a PaymentIntent, crediting it first if its completion has not arrived yet."""
    payment = await db.scalar(select(NrStripePayment).where(NrStripePayment.payment_intent_id == payment_intent))
    if payment is not None:
        return payment
    found = await client.get(
        "/v1/checkout/sessions",
        {"payment_intent": payment_intent, "limit": 1, "expand": ["data.payment_intent.latest_charge"]},
    )
    sessions = found.get("data") if isinstance(found.get("data"), list) else []
    if not sessions or not is_ours(sessions[0]):
        return None
    outcome = await fulfil_session(db, settings, sessions[0])
    if outcome.status != "paid":
        return None
    return await db.scalar(select(NrStripePayment).where(NrStripePayment.payment_intent_id == payment_intent))


def _prorated(payment: NrStripePayment, amount_minor: int) -> Decimal:
    """The credits ``amount_minor`` of the payment bought: refunds are prorated on the total, tax included."""
    if payment.amount_total_minor <= 0:
        return _ZERO
    share = _money(Decimal(amount_minor) * _money(payment.credits_granted) / Decimal(payment.amount_total_minor))
    remaining = _money(_money(payment.credits_granted) - _money(payment.credits_reversed))
    return max(_ZERO, min(share, remaining))


async def _locked_payment(db: AsyncSession, payment: NrStripePayment) -> NrOrg:
    org = await db.get(NrOrg, payment.org_id)
    if org is None:
        raise RuntimeError("A credited payment's organization row is missing")
    await lock_org(db, org.id)
    await db.refresh(payment)
    return org


async def apply_refund(
    db: AsyncSession, client: StripeClient, settings: BillingSettings, refund: Mapping[str, Any]
) -> str:
    """Reverse what a refund takes back, or restore it if the refund failed. Returns what happened, for the record.

    ``refund`` must come from Stripe's API, so its status is current whatever
    order its events arrived in.
    """
    refund_id = object_id(refund)
    payment_intent = object_id(refund.get("payment_intent"))
    amount = refund.get("amount")
    if refund_id is None or payment_intent is None or not isinstance(amount, int):
        return "refund is not tied to a payment"
    if bool(refund.get("livemode", settings.stripe_livemode)) != settings.stripe_livemode:
        return "livemode does not match the configured key"
    payment = await payment_for(db, client, settings, payment_intent)
    if payment is None:
        return "refund is not for a North Router credit purchase"
    org = await _locked_payment(db, payment)
    organization_id = org.otari_org_id
    reversal = await db.get(NrGrantEvent, f"stripe:refund:{refund_id}", populate_existing=True)
    status = refund.get("status")
    if status in ("failed", "canceled"):
        if reversal is None:
            return f"refund {status} before any credit was removed"
        restore = -_money(reversal.amount)
        if restore <= 0:
            return "nothing to restore"
        result = await apply_grant(
            db,
            organization_id=organization_id,
            amount=restore,
            idempotency_key=f"stripe:refund-failed:{refund_id}",
            reason=REFUND_FAILED_REASON,
            principal=PRINCIPAL,
            settings=settings,
            source_ref=refund_id,
        )
        if result["granted"]:
            payment.credits_reversed = _money(_money(payment.credits_reversed) - restore)
            logger.info("Stripe refund %s failed; restored %s credits", refund_id, restore)
            return f"restored {restore} credits"
        return "already restored"
    if reversal is not None:
        return "already reversed"
    credits = _prorated(payment, amount)
    if credits <= 0:
        return "nothing left to reverse"
    result = await apply_grant(
        db,
        organization_id=organization_id,
        amount=-credits,
        idempotency_key=f"stripe:refund:{refund_id}",
        reason=REFUND_REASON,
        principal=PRINCIPAL,
        settings=settings,
        source_ref=refund_id,
    )
    if result["granted"]:
        payment.credits_reversed = _money(_money(payment.credits_reversed) + credits)
        logger.info("Stripe refund %s reversed %s credits from organization %s", refund_id, credits, organization_id)
        return f"reversed {credits} credits"
    return "already reversed"


_DISPUTE_STATUS_PREFIX = "Payment disputed ("


def _dispute_status_reason(dispute_id: str) -> str:
    return f"{_DISPUTE_STATUS_PREFIX}{dispute_id})"


def _suspended_by_a_dispute(org: NrOrg) -> bool:
    return org.status == "suspended" and (org.suspend_reason or "").startswith(_DISPUTE_STATUS_PREFIX)


async def _another_dispute_open(db: AsyncSession, payment: NrStripePayment) -> bool:
    """Whether another of the organization's purchases is still disputed.

    A lost dispute keeps its payment marked disputed, so after one the operator
    reactivates the organization by hand.
    """
    found = await db.scalar(
        select(NrStripePayment.checkout_session_id)
        .where(
            NrStripePayment.org_id == payment.org_id,
            NrStripePayment.disputed.is_(True),
            NrStripePayment.checkout_session_id != payment.checkout_session_id,
        )
        .limit(1)
    )
    return found is not None


async def apply_dispute(
    db: AsyncSession,
    client: StripeClient,
    settings: BillingSettings,
    dispute: Mapping[str, Any],
    *,
    withdrawn: bool,
    effective_at: datetime,
) -> str:
    """Remove a disputed payment's credits and suspend the organization, or undo both when funds are reinstated."""
    dispute_id = object_id(dispute)
    payment_intent = object_id(dispute.get("payment_intent"))
    amount = dispute.get("amount")
    if dispute_id is None or payment_intent is None or not isinstance(amount, int):
        return "dispute is not tied to a payment"
    payment = await payment_for(db, client, settings, payment_intent)
    if payment is None:
        return "dispute is not for a North Router credit purchase"
    org = await _locked_payment(db, payment)
    withdrawn_key = f"stripe:dispute:{dispute_id}:withdrawn"
    status_reason = _dispute_status_reason(dispute_id)
    taken = await db.get(NrGrantEvent, withdrawn_key, populate_existing=True)
    if withdrawn and (taken is not None or payment.disputed):
        return "already removed"

    if withdrawn or taken is None:
        # A reinstatement that arrives first still records the withdrawal it undoes,
        # dated when the dispute opened, so the late withdrawal event is a no-op.
        when = effective_at
        if not withdrawn:
            opened = dispute.get("created")
            when = (
                datetime.fromtimestamp(opened, UTC) if isinstance(opened, int) else effective_at - timedelta(seconds=1)
            )
        if taken is None:
            credits = _prorated(payment, amount)
            if credits > 0:
                result = await apply_grant(
                    db,
                    organization_id=org.otari_org_id,
                    amount=-credits,
                    idempotency_key=withdrawn_key,
                    reason=DISPUTE_REASON,
                    principal=PRINCIPAL,
                    settings=settings,
                    source_ref=dispute_id,
                )
                if result["granted"]:
                    payment.credits_reversed = _money(_money(payment.credits_reversed) + credits)
            taken = await db.get(NrGrantEvent, withdrawn_key)
        # Read here, not only for the withdrawal's alert: when the reinstatement arrives first, the
        # late withdrawal changes nothing, and the card would never be read.
        await fraud_alerts.remember_card(client, payment, dispute.get("charge"))
        payment.disputed = True
        if payment.dispute_opened_at is None:
            # Stays set if the dispute is won, so the purchase never counts towards a higher limit.
            payment.dispute_opened_at = when
            payment.fraud_recorded_at = datetime.now(UTC)
        await db.refresh(org)
        # An operator's suspension is left as it is, so winning the dispute can never lift it.
        # A suspension from another dispute is taken over: it is lifted only once no dispute is open.
        kept = org.suspend_reason if org.status == "suspended" and not _suspended_by_a_dispute(org) else None
        applied = False
        if kept is None:
            applied, _ = await apply_status(
                db, org, status="suspended", reason=status_reason, effective_at=when, principal=PRINCIPAL
            )
        if kept is not None:
            suspended = f"no, it was already suspended ({kept})"
        else:
            suspended = "yes" if applied else "no, a newer status decision stands"
        if withdrawn:
            await notifications.alert_operator(
                db,
                key=f"dispute:{dispute_id}:withdrawn",
                title="A purchase was disputed",
                lines=[
                    f"Dispute: {dispute_id}",
                    f"PaymentIntent: {payment_intent}",
                    f"Organization: {org.otari_org_id}",
                    f"Disputed amount: {amount} (minor units)",
                    f"Credits removed: {-_money(taken.amount) if taken is not None else 0}",
                    f"Organization suspended: {suspended}",
                    "",
                    "Respond to the dispute in the Stripe Dashboard. If it is won, the credits are restored and",
                    "the suspension lifted automatically. If it is lost, the organization stays suspended until",
                    "an operator reactivates it.",
                    *await fraud_alerts.same_card_lines(db, payment),
                    *fraud_alerts.limit_lines(
                        await purchase_limit(db, settings, org, datetime.now(UTC)), datetime.now(UTC)
                    ),
                ],
            )
        logger.error(
            "Stripe dispute %s on organization %s: credits removed, suspension %s",
            dispute_id,
            org.otari_org_id,
            "applied" if applied else "not applied: " + suspended,
        )
        if withdrawn:
            return (
                "credits removed and organization suspended"
                if applied
                else f"credits removed, not suspended: {suspended}"
            )

    restore = -_money(taken.amount) if taken is not None else _ZERO
    if restore > 0:
        result = await apply_grant(
            db,
            organization_id=org.otari_org_id,
            amount=restore,
            idempotency_key=f"stripe:dispute:{dispute_id}:reinstated",
            reason=DISPUTE_REINSTATED_REASON,
            principal=PRINCIPAL,
            settings=settings,
            source_ref=dispute_id,
        )
        if result["granted"]:
            payment.credits_reversed = _money(_money(payment.credits_reversed) - restore)
    payment.disputed = False
    await db.refresh(org)
    # Only a dispute's suspension is lifted, and only once none of the organization's disputes is open.
    # An operator's suspension stays.
    if _suspended_by_a_dispute(org) and not await _another_dispute_open(db, payment):
        await apply_status(
            db,
            org,
            status="active",
            reason=f"Dispute closed ({dispute_id})",
            effective_at=effective_at,
            principal=PRINCIPAL,
        )
    logger.info("Stripe dispute %s on organization %s: funds reinstated", dispute_id, org.otari_org_id)
    return "credits restored"


async def record_dispute_already_won(
    db: AsyncSession, client: StripeClient, settings: BillingSettings, dispute: Mapping[str, Any]
) -> str:
    """Mark a purchase as once disputed, for a dispute that opened and was won while both its webhooks were missed.

    The dispute moved no credits in the end, so none are moved and the status is left alone. The
    purchase still never counts towards a higher purchase limit, and an older override is set aside.
    """
    payment = await db.scalar(
        select(NrStripePayment).where(
            NrStripePayment.payment_intent_id == object_id(dispute.get("payment_intent")),
            NrStripePayment.livemode == settings.stripe_livemode,
        )
    )
    if payment is None:
        return "dispute is not for a credited North Router purchase"
    await _locked_payment(db, payment)
    if payment.dispute_opened_at is not None:
        return "already recorded"
    opened = dispute.get("created")
    payment.dispute_opened_at = datetime.fromtimestamp(opened, UTC) if isinstance(opened, int) else datetime.now(UTC)
    payment.fraud_recorded_at = datetime.now(UTC)
    await fraud_alerts.remember_card(client, payment, dispute.get("charge"))
    logger.warning(
        "Stripe dispute %s on PaymentIntent %s was opened and won while its webhooks were missed; recorded",
        object_id(dispute),
        payment.payment_intent_id,
    )
    return "recorded a dispute already won"


EARLY_FRAUD_WARNING_APPLIED = "operator alerted"


async def apply_early_fraud_warning(
    db: AsyncSession, client: StripeClient, settings: BillingSettings, warning: Mapping[str, Any]
) -> str:
    """Record a Radar early fraud warning on its purchase and alert the operator.

    The purchase then never counts towards a higher purchase limit, the organization is held at the
    first tier, and an override set before it no longer raises the limit. Its status and credits do
    not change.
    """
    payment_intent = object_id(warning.get("payment_intent"))
    charge: Any = warning.get("charge")
    if payment_intent is None and object_id(charge) is not None:
        # Older API versions name only the charge.
        charge = await client.get(f"/v1/charges/{object_id(charge)}")
        payment_intent = object_id(charge.get("payment_intent"))
    if payment_intent is None:
        return "warning is not tied to a payment"
    payment = await payment_for(db, client, settings, payment_intent)
    if payment is None:
        return "warning is not for a North Router credit purchase"
    org = await _locked_payment(db, payment)
    await fraud_alerts.remember_card(client, payment, charge)
    if payment.early_fraud_warning_at is None:
        created = warning.get("created")
        payment.early_fraud_warning_at = (
            datetime.fromtimestamp(created, UTC) if isinstance(created, int) else datetime.now(UTC)
        )
        payment.fraud_recorded_at = datetime.now(UTC)
    limit = await purchase_limit(db, settings, org, datetime.now(UTC))
    await fraud_alerts.alert_early_fraud_warning(db, payment, org, warning, limit)
    logger.error(
        "Radar early fraud warning %s on organization %s, PaymentIntent %s",
        object_id(warning),
        org.otari_org_id,
        payment_intent,
    )
    return EARLY_FRAUD_WARNING_APPLIED
