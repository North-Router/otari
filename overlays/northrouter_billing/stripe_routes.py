"""Stripe routes: buying credits, reading purchases, the signed webhook, and the reconcile job.

Session routes act on the caller's active organization and need an owner or admin.
The webhook's only credential is Stripe's signature over the raw body. Reconcile
takes the billing service token or the master key, like the other cron routes.
"""

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.api.deps import get_config, get_current_identity, get_db, refuse_access_tokens
from gateway.core.config import GatewayConfig
from gateway.models.tenancy import User as TenancyUser
from gateway.services.tenancy import OrganizationService
from northrouter_billing import notifications
from northrouter_billing.adapter import insert_if_absent
from northrouter_billing.credit_routes import _caller_org
from northrouter_billing.models import (
    NrGrantEvent,
    NrStripeCheckout,
    NrStripeCustomer,
    NrStripeEvent,
    NrStripePayment,
    _money,
)
from northrouter_billing.purchases import (
    EARLY_FRAUD_WARNING_APPLIED,
    NOT_CREDITED_ADVICE,
    PURCHASE_GRANT_PREFIX,
    FulfilOutcome,
    PurchaseRefused,
    apply_dispute,
    apply_early_fraud_warning,
    apply_refund,
    create_checkout,
    fulfil_session,
    is_ours,
    parse_purchase_amount,
    quote_purchase,
    record_dispute_already_won,
    record_expired_checkouts,
)
from northrouter_billing.routes import SettingsDep, require_billing_service
from northrouter_billing.settings import BillingSettings
from northrouter_billing.stripe_client import StripeClient, StripeError, object_id

stripe_router = APIRouter(prefix="/nr/billing", tags=["NorthRouter billing"])
logger = logging.getLogger(__name__)

SIGNATURE_TOLERANCE_SECONDS = 300
RECONCILE_DEFAULT_WINDOW = timedelta(days=3)
RECONCILE_MAX_WINDOW = timedelta(days=90)
RECONCILE_PAGES = 5
PURCHASES_PAGE_MAX = 50
_STRIPE_DOWN = "Stripe could not be reached. Try again in a moment."
SUSPENDED_NO_PURCHASE = "This organization is suspended, so it cannot buy credits. Contact North Router support."
_MINOR = Decimal("100")


class CheckoutRequest(BaseModel):
    """A credit purchase: how many Canadian dollars of credits, and the dashboard's key for this attempt."""

    model_config = ConfigDict(extra="forbid")

    amount_cad: str = Field(min_length=1, max_length=32)
    idempotency_key: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ReconcileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: AwareDatetime | None = None


def stripe_client(settings: SettingsDep) -> StripeClient | None:
    """The Stripe client routes use; tests override this dependency with one on a fake transport."""
    if settings.stripe_secret_key is None:
        return None
    return StripeClient(settings.stripe_secret_key, settings.stripe_api_version)


StripeDep = Annotated[StripeClient | None, Depends(stripe_client)]


_NO_PURCHASES = "Credit purchases are not available"


def _require_purchases(settings: BillingSettings, client: StripeClient | None) -> StripeClient:
    if not settings.purchases_enabled or client is None:
        raise HTTPException(status_code=404, detail=_NO_PURCHASES)
    return client


def _billing_url(settings: BillingSettings, config: GatewayConfig) -> str:
    url = settings.billing_url or config.ui_link("/billing")
    if not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise HTTPException(status_code=503, detail="The billing page address is not configured")
    return url


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _amount(minor: Any) -> str | None:
    return f"{Decimal(minor) / _MINOR:.2f}" if isinstance(minor, int) else None


def _outcome_view(session_id: str, outcome: FulfilOutcome, credits: Decimal) -> dict[str, Any]:
    return {
        "id": session_id,
        "status": outcome.status,
        "credits": str(_money(outcome.credits if outcome.credits is not None else credits)),
        "balance_after": str(outcome.balance_after) if outcome.balance_after is not None else None,
    }


@stripe_router.get("/me/purchase-quote")
async def get_purchase_quote(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
    amount_cad: Annotated[str, Query(min_length=1, max_length=32)],
) -> dict[str, Any]:
    """What buying ``amount_cad`` credits charges before tax: the credits, the service fee and their sum.

    Checkout charges exactly this, and Stripe adds the sales tax for the customer's address.
    """
    if not settings.purchases_enabled:
        raise HTTPException(status_code=404, detail=_NO_PURCHASES)
    await _caller_org(identity, db, manager=False)
    try:
        amount = parse_purchase_amount(amount_cad, settings)
    except PurchaseRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {"currency": "CAD", **quote_purchase(amount, settings).view()}


@stripe_router.post("/me/checkout-sessions")
async def create_checkout_session(
    body: CheckoutRequest,
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
    client: StripeDep,
) -> dict[str, Any]:
    """Start a credit purchase on Stripe Checkout; the dashboard sends the browser to the returned ``url``."""
    stripe = _require_purchases(settings, client)
    otari_org_id, org, _role = await _caller_org(identity, db, manager=True)
    # An operator can stop one organization's purchases; an organization with no billing
    # row (created outside signup, never provisioned) is refused until an operator creates it.
    if org is None or not org.purchases_allowed:
        raise HTTPException(status_code=404, detail=_NO_PURCHASES)
    # It could not spend the credits, and a dispute's suspension must not be bought around.
    if org.status == "suspended":
        raise HTTPException(status_code=403, detail=SUSPENDED_NO_PURCHASE)
    if identity.email_verified_at is None:
        raise HTTPException(status_code=403, detail="Verify your email address before buying credits.")
    billing_url = _billing_url(settings, config)
    organization = await OrganizationService(db, membership_listener=None).organizations.get(otari_org_id)
    # Open checkouts Stripe expired to make room. They are recorded even if this request rolls back.
    expired: list[str] = []
    try:
        amount = parse_purchase_amount(body.amount_cad, settings)
        created = await create_checkout(
            db,
            stripe,
            settings,
            org=org,
            organization_name=organization.name if organization is not None else "North Router organization",
            user_id=identity.id,
            email=identity.email,
            amount=amount,
            client_key=body.idempotency_key,
            billing_url=billing_url,
            expired=expired,
        )
    except PurchaseRefused as exc:
        await db.rollback()
        await record_expired_checkouts(db, expired, datetime.now(UTC))
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except StripeError as exc:
        await db.rollback()
        await record_expired_checkouts(db, expired, datetime.now(UTC))
        logger.error("Stripe refused a checkout for organization %s: %s", otari_org_id, exc)
        raise HTTPException(status_code=502, detail=_STRIPE_DOWN) from exc
    await db.commit()
    return created


@stripe_router.get("/me/checkout-sessions/{session_id}", dependencies=[Depends(refuse_access_tokens)])
async def confirm_checkout_session(
    session_id: str,
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
    client: StripeDep,
) -> dict[str, Any]:
    """Where a purchase stands when the customer returns from Stripe; credits it if paid and not yet credited."""
    stripe = _require_purchases(settings, client)
    otari_org_id, org, _role = await _caller_org(identity, db, manager=True)
    checkout = await db.get(NrStripeCheckout, session_id) if session_id.startswith("cs_") else None
    if checkout is None or org is None or checkout.org_id != org.id or checkout.livemode != settings.stripe_livemode:
        raise HTTPException(status_code=404, detail="Purchase not found")
    try:
        session = await stripe.get(f"/v1/checkout/sessions/{session_id}", _WITH_CHARGE)
    except StripeError as exc:
        if exc.is_not_found:
            # Stripe reached and answered: this key's account has no such session.
            logger.error("Stripe has no checkout %s on this account", session_id)
            raise HTTPException(status_code=404, detail="Purchase not found") from exc
        logger.error("Stripe could not return checkout %s: %s", session_id, exc)
        raise HTTPException(status_code=502, detail=_STRIPE_DOWN) from exc
    if session.get("client_reference_id") != str(otari_org_id):
        raise HTTPException(status_code=404, detail="Purchase not found")
    outcome = await fulfil_session(db, settings, session)
    await db.commit()
    return _outcome_view(session_id, outcome, _money(checkout.credits))


def _purchase_row(session: Mapping[str, Any], disputed: bool | None = None) -> dict[str, Any]:
    """One purchase for ``/me/purchases``. ``disputed`` is our record's flag when the purchase was credited.

    Stripe's ``charge.disputed`` stays true after a dispute is won, so the payment row, which a
    reinstatement clears, decides; Stripe's flag is used only for a purchase not yet credited.
    """
    payment_intent = session.get("payment_intent")
    charge = _mapping(_mapping(payment_intent).get("latest_charge"))
    invoice = _mapping(session.get("invoice"))
    totals = _mapping(session.get("total_details"))
    total = _int(session.get("amount_total"))
    refunded = _int(charge.get("amount_refunded"))
    if disputed if disputed is not None else charge.get("disputed"):
        status = "disputed"
    elif total > 0 and refunded >= total:
        status = "refunded"
    elif refunded > 0:
        status = "partially_refunded"
    elif session.get("payment_status") == "paid":
        status = "paid"
    else:
        status = "processing"
    metadata = _mapping(session.get("metadata"))
    created = session.get("created")
    return {
        "id": object_id(session),
        "created_at": datetime.fromtimestamp(created, UTC).isoformat() if isinstance(created, int) else None,
        "currency": str(session.get("currency") or "cad").upper(),
        "amount_subtotal": _amount(session.get("amount_subtotal")),
        "amount_tax": _amount(totals.get("amount_tax")),
        "amount_total": _amount(session.get("amount_total")),
        "amount_refunded": _amount(refunded),
        "credits": metadata.get("credits"),
        # A purchase made before the service fee carries none.
        "service_fee": metadata.get("service_fee", "0.00"),
        "status": status,
        "receipt_url": charge.get("receipt_url"),
        "invoice_number": invoice.get("number"),
        "invoice_url": invoice.get("hosted_invoice_url"),
        "invoice_pdf": invoice.get("invoice_pdf"),
    }


@stripe_router.get("/me/purchases", dependencies=[Depends(refuse_access_tokens)])
async def list_my_purchases(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
    client: StripeDep,
    limit: Annotated[int, Query(ge=1, le=PURCHASES_PAGE_MAX)] = 10,
    cursor: Annotated[str | None, Query(max_length=255, pattern=r"^cs_[A-Za-z0-9_]+$")] = None,
) -> dict[str, Any]:
    """The organization's completed purchases, read live from Stripe: amounts, tax, refunds, receipt and invoice."""
    stripe = _require_purchases(settings, client)
    _otari_org_id, org, _role = await _caller_org(identity, db, manager=True)
    customer = (
        await db.scalar(
            select(NrStripeCustomer.stripe_customer_id).where(
                NrStripeCustomer.org_id == org.id, NrStripeCustomer.livemode == settings.stripe_livemode
            )
        )
        if org is not None
        else None
    )
    if customer is None:
        return {"data": [], "next_cursor": None}
    params: dict[str, Any] = {
        "customer": customer,
        "status": "complete",
        "limit": limit,
        "expand": ["data.payment_intent.latest_charge", "data.invoice"],
    }
    if cursor is not None:
        params["starting_after"] = cursor
    try:
        page = await stripe.get("/v1/checkout/sessions", params)
    except StripeError as exc:
        logger.error("Stripe could not list purchases: %s", exc)
        raise HTTPException(status_code=502, detail=_STRIPE_DOWN) from exc
    sessions = [item for item in page.get("data") or [] if isinstance(item, Mapping)]
    ours = [item for item in sessions if is_ours(item)]
    ids = [session_id for item in ours if (session_id := object_id(item)) is not None]
    flags: dict[str, bool] = {}
    if ids:
        found = await db.execute(
            select(NrStripePayment.checkout_session_id, NrStripePayment.disputed).where(
                NrStripePayment.checkout_session_id.in_(ids)
            )
        )
        flags = {paid_session: disputed for paid_session, disputed in found.all()}
    rows = [_purchase_row(item, flags.get(object_id(item) or "")) for item in ours]
    next_cursor = object_id(sessions[-1]) if page.get("has_more") and sessions else None
    return {"data": rows, "next_cursor": next_cursor}


PurchaseDocument = Literal["receipt", "invoice"]
_NO_DOCUMENT = {
    "receipt": "Stripe has no receipt for this purchase yet. Try again in a few minutes.",
    "invoice": "No invoice was issued for this purchase. Its receipt is on the Billing page.",
}


def _is_stripe_page(url: object) -> bool:
    """Whether ``url`` is an https page on Stripe's own domain, as the dashboard requires of its links."""
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "stripe.com" or host.endswith(".stripe.com"))


def _document_page(status_code: int, message: str) -> Response:
    # A browser tab opens this route, so a refusal reads as a sentence rather than JSON.
    return PlainTextResponse(message, status_code=status_code, headers={"Cache-Control": "no-store"})


@stripe_router.get(
    "/me/purchases/{session_id}/{document}", response_model=None, dependencies=[Depends(refuse_access_tokens)]
)
async def open_purchase_document(
    session_id: str,
    document: PurchaseDocument,
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
    client: StripeDep,
) -> Response:
    """Send the browser to Stripe's receipt or invoice for one of the organization's credited purchases.

    The dashboard links here rather than to Stripe: Stripe's hosted links are
    read from Stripe when followed, so a link on an old row never goes stale.
    The invoice is the PDF where Stripe has one, else its hosted page.
    """
    stripe = _require_purchases(settings, client)
    _otari_org_id, org, _role = await _caller_org(identity, db, manager=True)
    payment = await db.get(NrStripePayment, session_id) if session_id.startswith("cs_") else None
    if payment is None or org is None or payment.org_id != org.id or payment.livemode != settings.stripe_livemode:
        return _document_page(404, "This purchase was not found.")
    try:
        session = await stripe.get(
            f"/v1/checkout/sessions/{session_id}", {"expand": ["payment_intent.latest_charge", "invoice"]}
        )
    except StripeError as exc:
        if exc.is_not_found:
            logger.error("Stripe has no checkout %s on this account", session_id)
            return _document_page(404, "This purchase was not found.")
        logger.error("Stripe could not return checkout %s for its %s: %s", session_id, document, exc)
        return _document_page(502, _STRIPE_DOWN)
    row = _purchase_row(session)
    url = row["receipt_url"] if document == "receipt" else row["invoice_pdf"] or row["invoice_url"]
    if not _is_stripe_page(url):
        return _document_page(404, _NO_DOCUMENT[document])
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


# Webhook


class SignatureError(Exception):
    """A webhook body Stripe did not sign with a configured secret, or signed too long ago."""


def verify_signature(payload: bytes, header: str | None, secrets: tuple[str, ...], *, now: float | None = None) -> None:
    """Check ``Stripe-Signature`` over the raw body against every accepted secret, in constant time.

    Raises:
        SignatureError: the header is missing or malformed, its timestamp is more
            than five minutes from now, or no ``v1`` signature matches.

    """
    if not header or not secrets:
        raise SignatureError("missing signature")
    timestamp: int | None = None
    signatures: list[str] = []
    for item in header.split(","):
        key, _, value = item.strip().partition("=")
        if key == "t":
            try:
                timestamp = int(value)
            except ValueError as exc:
                raise SignatureError("malformed timestamp") from exc
        elif key == "v1" and value:
            signatures.append(value)
    if timestamp is None or not signatures:
        raise SignatureError("malformed signature header")
    current = time.time() if now is None else now
    if abs(current - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise SignatureError("timestamp outside the tolerance")
    signed = f"{timestamp}.".encode() + payload
    matched = False
    for secret in secrets:
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        for signature in signatures:
            # Every pair is compared, so the time taken does not say which secret matched.
            matched = hmac.compare_digest(expected, signature) or matched
    if not matched:
        raise SignatureError("no signature matches")


# A session read with its charge, which carries the card's fingerprint.
_WITH_CHARGE = {"expand": ["payment_intent.latest_charge"]}


def _event_time(event: Mapping[str, Any]) -> datetime:
    created = event.get("created")
    return datetime.fromtimestamp(created, UTC) if isinstance(created, int) else datetime.now(UTC)


async def handle_event(
    db: AsyncSession, client: StripeClient, settings: BillingSettings, event: Mapping[str, Any]
) -> tuple[str, str]:
    """Apply one verified event. Returns ``(outcome, detail)``; the caller records and commits it.

    Every handler re-reads its object from Stripe, so state comes from Stripe as it
    is now, not as the event saw it.
    """
    event_type = str(event.get("type") or "")
    data = _mapping(event.get("data"))
    obj = _mapping(data.get("object"))
    obj_id = object_id(obj)
    if obj_id is None:
        return "ignored", "event has no object"

    if event_type in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session = await client.get(f"/v1/checkout/sessions/{obj_id}", _WITH_CHARGE)
        outcome = await fulfil_session(db, settings, session)
        if outcome.status == "paid":
            return "applied", "credited" if outcome.granted else "already credited"
        return "ignored", outcome.detail or f"session {outcome.status}"
    if event_type in ("checkout.session.expired", "checkout.session.async_payment_failed"):
        return "ignored", "nothing to credit"
    if event_type in ("refund.created", "refund.updated", "refund.failed"):
        refund = await client.get(f"/v1/refunds/{obj_id}")
        return "applied", await apply_refund(db, client, settings, refund)
    if event_type == "charge.refunded":
        refunds = await client.get("/v1/refunds", {"charge": obj_id, "limit": 100})
        details = [
            await apply_refund(db, client, settings, refund)
            for refund in refunds.get("data") or []
            if isinstance(refund, Mapping)
        ]
        return "applied", "; ".join(details) or "no refunds"
    if event_type in ("charge.dispute.funds_withdrawn", "charge.dispute.funds_reinstated"):
        dispute = await client.get(f"/v1/disputes/{obj_id}")
        detail = await apply_dispute(
            db,
            client,
            settings,
            dispute,
            withdrawn=event_type.endswith("withdrawn"),
            effective_at=_event_time(event),
        )
        return "applied", detail
    if event_type == "radar.early_fraud_warning.created":
        warning = await client.get(f"/v1/radar/early_fraud_warnings/{obj_id}")
        return "applied", await apply_early_fraud_warning(db, client, settings, warning)
    return "ignored", "event type not handled"


async def _record_event(
    db: AsyncSession, event_id: str, event_type: str, livemode: bool, object_ref: str | None, outcome: str, detail: str
) -> None:
    now = datetime.now(UTC)
    values = {
        "event_id": event_id,
        "type": event_type[:128],
        "livemode": livemode,
        "outcome": outcome,
        "object_id": object_ref,
        "detail": detail[:500],
        "received_at": now,
        "processed_at": now,
    }
    if not await insert_if_absent(db, NrStripeEvent, values, ["event_id"]):
        row = await db.get(NrStripeEvent, event_id, populate_existing=True)
        if row is not None:
            row.outcome = outcome
            row.detail = detail[:500]
            row.processed_at = now


@stripe_router.post("/stripe/webhook", include_in_schema=False)
async def stripe_webhook(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
    client: StripeDep,
) -> Any:
    """Receive a Stripe event: verify, dedupe, apply, and record it in one transaction."""
    if not settings.stripe_webhook_secrets or client is None:
        raise HTTPException(status_code=404, detail="Not Found")
    payload = await request.body()
    try:
        verify_signature(payload, request.headers.get("Stripe-Signature"), settings.stripe_webhook_secrets)
    except SignatureError as exc:
        logger.warning("Rejected a Stripe webhook: %s", exc)
        return JSONResponse(status_code=400, content={"detail": "invalid signature"})
    try:
        event = json.loads(payload)
    except json.JSONDecodeError:
        return JSONResponse(status_code=400, content={"detail": "invalid payload"})
    event_id = event.get("id") if isinstance(event, dict) else None
    if not isinstance(event_id, str) or not event_id.startswith("evt_"):
        return JSONResponse(status_code=400, content={"detail": "invalid payload"})
    event_type = str(event.get("type") or "")
    livemode = bool(event.get("livemode"))
    data = _mapping(event.get("data"))
    object_ref = object_id(data.get("object"))

    # Claim the event first, so a concurrent delivery of it waits here and then sees it done.
    claimed = await insert_if_absent(
        db,
        NrStripeEvent,
        {
            "event_id": event_id,
            "type": event_type[:128],
            "livemode": livemode,
            "outcome": "applied",
            "object_id": object_ref,
            "received_at": datetime.now(UTC),
            "processed_at": datetime.now(UTC),
        },
        ["event_id"],
    )
    if not claimed:
        existing = await db.get(NrStripeEvent, event_id, populate_existing=True)
        if existing is not None and existing.outcome != "failed":
            await db.rollback()
            return {"received": True, "duplicate": True}

    try:
        if livemode != settings.stripe_livemode:
            outcome, detail = "ignored", "livemode does not match the configured key"
            logger.warning("Ignored Stripe event %s: livemode does not match the configured key", event_id)
        else:
            outcome, detail = await handle_event(db, client, settings, event)
        await _record_event(db, event_id, event_type, livemode, object_ref, outcome, detail)
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.exception("Stripe event %s (%s) failed; Stripe will retry it", event_id, event_type)
        try:
            await _record_event(
                db, event_id, event_type, livemode, object_ref, "failed", f"{type(exc).__name__}: {exc}"[:500]
            )
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("Could not record the failure of Stripe event %s", event_id)
        return JSONResponse(status_code=500, content={"detail": "event could not be applied"})
    return {"received": True, "outcome": outcome}


# Reconcile


async def _pages(client: StripeClient, path: str, params: dict[str, Any]) -> tuple[list[Mapping[str, Any]], bool]:
    """Up to ``RECONCILE_PAGES`` pages of a Stripe list; the flag says whether more remain."""
    items: list[Mapping[str, Any]] = []
    cursor: str | None = None
    for _ in range(RECONCILE_PAGES):
        page = await client.get(path, {**params, "limit": 100, **({"starting_after": cursor} if cursor else {})})
        batch = [item for item in page.get("data") or [] if isinstance(item, Mapping)]
        items.extend(batch)
        if not page.get("has_more") or not batch:
            return items, False
        cursor = object_id(batch[-1])
    return items, True


async def _recent_pages(client: StripeClient, path: str, since: datetime) -> tuple[list[Mapping[str, Any]], bool]:
    """A Stripe list, newest first, read until it reaches objects created before ``since``.

    For a list whose ``created`` filter is not relied on: the objects come back newest first,
    so reading stops at the first page that reaches back past ``since``.
    """
    items: list[Mapping[str, Any]] = []
    cursor: str | None = None
    cutoff = int(since.timestamp())
    for _ in range(RECONCILE_PAGES):
        page = await client.get(path, {"limit": 100, **({"starting_after": cursor} if cursor else {})})
        batch = [item for item in page.get("data") or [] if isinstance(item, Mapping)]
        items.extend(item for item in batch if _int(item.get("created")) >= cutoff)
        if not page.get("has_more") or not batch or any(_int(item.get("created")) < cutoff for item in batch):
            return items, False
        cursor = object_id(batch[-1])
    return items, True


def _expected_reversed(payment: NrStripePayment, charge: Mapping[str, Any]) -> Decimal:
    refunded = _int(charge.get("amount_refunded"))
    if payment.amount_total_minor <= 0:
        return _money(0)
    return min(
        _money(payment.credits_granted),
        _money(Decimal(refunded) * _money(payment.credits_granted) / Decimal(payment.amount_total_minor)),
    )


def _dispute_movement(dispute: Mapping[str, Any]) -> tuple[bool, datetime] | None:
    """What a dispute has done to the funds, from its balance transactions: ``(withdrawn, when)``.

    A reinstatement wins, as it undoes the withdrawal; ``None`` when no funds have moved,
    as with an inquiry.
    """
    moves = [move for move in dispute.get("balance_transactions") or [] if isinstance(move, Mapping)]
    for withdrawn, sign in ((False, 1), (True, -1)):
        times = [_int(move.get("created")) for move in moves if _int(move.get("amount")) * sign > 0]
        if times:
            return withdrawn, datetime.fromtimestamp(max(times), UTC)
    return None


@stripe_router.post("/stripe/reconcile")
async def reconcile_stripe(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
    client: StripeDep,
    body: ReconcileRequest | None = None,
) -> dict[str, Any]:
    """Credit any paid purchase and apply any refund, dispute or early fraud warning the webhook missed.

    Also reports drift.

    Looks back three days unless ``since`` says otherwise (at most 90). A dispute is found
    by when it opened, so a reinstatement more than the window after that needs a longer
    ``since``. ``more`` is true when the window held more than one pass reads. Stripe lists
    newest first, so what was left unread is the oldest part, nearest ``since``, and a later
    ``since`` would not reach it: run reconcile often enough that a window never fills.
    """
    if client is None:
        raise HTTPException(status_code=503, detail="NORTHROUTER_STRIPE_SECRET_KEY is not configured")
    now = datetime.now(UTC)
    since = now - RECONCILE_DEFAULT_WINDOW
    if body is not None and body.since is not None:
        since = body.since.astimezone(UTC)
    if since < now - RECONCILE_MAX_WINDOW:
        raise HTTPException(status_code=422, detail="since must be within the last 90 days")
    window = {"created": {"gte": int(since.timestamp())}}
    try:
        sessions, more_sessions = await _pages(
            client,
            "/v1/checkout/sessions",
            {**window, "status": "complete", "expand": ["data.payment_intent.latest_charge"]},
        )
        refunds, more_refunds = await _pages(client, "/v1/refunds", window)
        disputes, more_disputes = await _pages(client, "/v1/disputes", window)
    except StripeError as exc:
        logger.error("Reconcile could not read from Stripe: %s", exc)
        raise HTTPException(status_code=502, detail=_STRIPE_DOWN) from exc
    failures: list[dict[str, str]] = []
    try:
        warnings, more_warnings = await _recent_pages(client, "/v1/radar/early_fraud_warnings", since)
    except StripeError as exc:
        # A key without the Radar read still reconciles everything else; the failure alert says why.
        logger.error("Reconcile could not read early fraud warnings from Stripe: %s", exc)
        warnings, more_warnings = [], False
        # A 403 means the key lacks the Radar early fraud warning read.
        failures.append({"object": "early fraud warnings", "error": f"StripeError {exc.status or 'unreachable'}"})

    fulfilled = 0
    refunds_applied = 0
    disputes_applied = 0
    warnings_applied = 0
    drift: list[dict[str, Any]] = []
    for session in sessions:
        if not is_ours(session) or bool(session.get("livemode")) != settings.stripe_livemode:
            continue
        session_id = object_id(session) or ""
        try:
            if await db.get(NrGrantEvent, f"{PURCHASE_GRANT_PREFIX}{session_id}") is None:
                # The listed copy is a Stripe API read, so it is as good as a re-fetch.
                outcome = await fulfil_session(db, settings, session)
                await db.commit()
                fulfilled += int(outcome.granted)
                if outcome.status == "rejected":
                    drift.append({"checkout_session": session_id, "problem": outcome.detail})
        except Exception as exc:
            await db.rollback()
            logger.exception("Reconcile could not credit checkout %s", session_id)
            failures.append({"object": session_id, "error": type(exc).__name__})
    for refund in refunds:
        refund_id = object_id(refund) or ""
        if await db.get(NrGrantEvent, f"stripe:refund:{refund_id}") is not None and refund.get("status") not in (
            "failed",
            "canceled",
        ):
            continue
        try:
            detail = await apply_refund(db, client, settings, refund)
            await db.commit()
            refunds_applied += int(detail.startswith(("reversed", "restored")))
        except Exception as exc:
            await db.rollback()
            logger.exception("Reconcile could not apply refund %s", refund_id)
            failures.append({"object": refund_id, "error": type(exc).__name__})
    for dispute in disputes:
        if bool(dispute.get("livemode")) != settings.stripe_livemode:
            continue
        dispute_id = object_id(dispute) or ""
        movement = _dispute_movement(dispute)
        if movement is None:
            continue
        withdrawn, effective_at = movement
        if await db.get(NrGrantEvent, f"stripe:dispute:{dispute_id}:{'withdrawn' if withdrawn else 'reinstated'}"):
            continue
        if not withdrawn:
            # A reinstatement only has something to undo: a recorded withdrawal or a payment still marked disputed.
            # Both missed nets to nothing, and applying it would suspend and reactivate the organization.
            taken = await db.get(NrGrantEvent, f"stripe:dispute:{dispute_id}:withdrawn")
            disputed = await db.scalar(
                select(NrStripePayment.disputed).where(
                    NrStripePayment.payment_intent_id == object_id(dispute.get("payment_intent"))
                )
            )
            if taken is None and not disputed:
                # The purchase is still marked as once disputed, so it never raises the purchase limit.
                try:
                    await record_dispute_already_won(db, client, settings, dispute)
                    await db.commit()
                except Exception as exc:
                    await db.rollback()
                    logger.exception("Reconcile could not record dispute %s", dispute_id)
                    failures.append({"object": dispute_id, "error": type(exc).__name__})
                continue
        try:
            # A dispute on a payment that isn't ours comes back as a sentence, and changes nothing.
            detail = await apply_dispute(db, client, settings, dispute, withdrawn=withdrawn, effective_at=effective_at)
            await db.commit()
            disputes_applied += int(detail.startswith(("credits removed", "credits restored")))
        except Exception as exc:
            await db.rollback()
            logger.exception("Reconcile could not apply dispute %s", dispute_id)
            failures.append({"object": dispute_id, "error": type(exc).__name__})
    for warning in warnings:
        if bool(warning.get("livemode")) != settings.stripe_livemode:
            continue
        warning_id = object_id(warning) or ""
        warned = await db.scalar(
            select(NrStripePayment.early_fraud_warning_at).where(
                NrStripePayment.payment_intent_id == object_id(warning.get("payment_intent"))
            )
        )
        if warned is not None:
            continue
        try:
            # The listed copy is a Stripe API read, as the webhook's re-fetch is.
            detail = await apply_early_fraud_warning(db, client, settings, warning)
            await db.commit()
            warnings_applied += int(detail == EARLY_FRAUD_WARNING_APPLIED)
        except Exception as exc:
            await db.rollback()
            logger.exception("Reconcile could not apply early fraud warning %s", warning_id)
            failures.append({"object": warning_id, "error": type(exc).__name__})

    for session in sessions:
        if not is_ours(session) or session.get("payment_status") != "paid":
            continue
        session_id = object_id(session) or ""
        payment = await db.get(NrStripePayment, session_id, populate_existing=True)
        intent = session.get("payment_intent")
        charge = intent.get("latest_charge") if isinstance(intent, Mapping) else None
        if payment is None:
            if not any(item.get("checkout_session") == session_id for item in drift):
                drift.append({"checkout_session": session_id, "problem": "paid but not credited"})
            continue
        if not isinstance(charge, Mapping) or payment.disputed or charge.get("disputed"):
            continue
        expected = _expected_reversed(payment, charge)
        if abs(expected - _money(payment.credits_reversed)) > Decimal("0.01"):
            drift.append(
                {
                    "checkout_session": session_id,
                    "problem": "credits reversed do not match the amount refunded",
                    "expected_reversed": str(expected),
                    "reversed": str(_money(payment.credits_reversed)),
                }
            )
    for item in drift:
        logger.error("Stripe reconcile drift: %s", item)
        await notifications.alert_operator(
            db,
            key=f"drift:{item.get('checkout_session')}:{item.get('problem')}",
            title="Credits and Stripe disagree",
            lines=[
                *(f"{name}: {value}" for name, value in item.items()),
                "",
                *(
                    (
                        "Found by POST /stripe/reconcile. Check the payment in the Stripe Dashboard and the",
                        "organization's credit activity, then grant or reverse the difference by hand.",
                    )
                    if "expected_reversed" in item
                    else NOT_CREDITED_ADVICE
                ),
            ],
        )
    today = now.date().isoformat()
    for failure in failures:
        await notifications.alert_operator(
            db,
            key=f"reconcile-failure:{failure['object']}:{today}",
            title="Reconcile could not apply a Stripe object",
            lines=[
                f"Object: {failure['object']}",
                f"Error: {failure['error']}",
                "",
                "The next reconcile run tries again; the logs have the traceback.",
            ],
        )
    await db.commit()
    return {
        "since": since.isoformat(),
        "checked_sessions": len(sessions),
        "checked_refunds": len(refunds),
        "checked_disputes": len(disputes),
        "fulfilled": fulfilled,
        "refunds_applied": refunds_applied,
        "disputes_applied": disputes_applied,
        "checked_early_fraud_warnings": len(warnings),
        "early_fraud_warnings_applied": warnings_applied,
        "failures": failures,
        "drift": drift,
        "more": more_sessions or more_refunds or more_disputes or more_warnings,
    }
