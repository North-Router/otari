"""Stripe credit purchases: checkout, fulfilment, the signed webhook, refunds, disputes and reconcile.

Stripe is a fake behind httpx's mock transport, so the real client's encoding,
headers and error handling run and nothing touches the network.
"""

import asyncio
import hashlib
import hmac
import itertools
import json
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import northrouter_billing.purchases as purchases_module
import northrouter_billing.stripe_client as stripe_client_module
from conftest import SERVICE_TOKEN, configure_from_environment, seed_tenancy_org
from gateway.api.deps import get_config, get_db
from gateway.container import build_container
from gateway.core.config import GatewayConfig
from gateway.exceptions import TenancyError
from gateway.models.tenancy import DashboardSession
from gateway.models.tenancy import User as TenancyUser
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from northrouter_billing.adapter import NorthRouterBillingAdapter, post_ledger
from northrouter_billing.credit_routes import credit_router
from northrouter_billing.grants import apply_grant
from northrouter_billing.models import (
    NrGrantEvent,
    NrLedgerEntry,
    NrNotification,
    NrOrg,
    NrStripeCheckout,
    NrStripeCustomer,
    NrStripeEvent,
    NrStripePayment,
)
from northrouter_billing.purchase_limit_routes import purchase_limit_router
from northrouter_billing.purchases import (
    CHECKOUTS_PER_USER_PER_HOUR,
    NOT_CREDITED_ADVICE,
    fulfil_session,
    quote_purchase,
)
from northrouter_billing.routes import GrantRequest, billing_router, grant_funds
from northrouter_billing.settings import current_settings, load_settings
from northrouter_billing.stripe_client import StripeClient, StripeError, encode_form
from northrouter_billing.stripe_routes import SignatureError, stripe_client, stripe_router, verify_signature

SECRET_KEY = "sk_test_fake0123456789"
WEBHOOK_SECRET = "whsec_test_current_0123456789"
PREVIOUS_WEBHOOK_SECRET = "whsec_test_previous_0123456789"
BILLING_URL = "https://app.example.ca/billing"
SERVICE = {"Authorization": f"Bearer {SERVICE_TOKEN}"}
BASE = "/api/v1/nr/billing"


class FakeStripe:
    """Just enough of Stripe's API, with its list, expand and idempotency behaviour, for the overlay's calls."""

    def __init__(self, *, livemode: bool = False) -> None:
        self.livemode = livemode
        self.customers: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.charges: dict[str, dict[str, Any]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.disputes: dict[str, dict[str, Any]] = {}
        self.warnings: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.forms: list[dict[str, str]] = []
        self.idempotent: dict[str, tuple[dict[str, str], dict[str, Any]]] = {}
        # Keys whose first request Stripe is still processing.
        self.in_flight: set[str] = set()
        self.fail_next: list[int] = []
        self.fail_session_creates = 0
        self.before_request: Callable[[httpx.Request], Awaitable[None]] | None = None
        self._ids = itertools.count(1)
        self._clock = itertools.count(int(time.time()) - 600)

    def _id(self, prefix: str) -> str:
        return f"{prefix}_test_{next(self._ids):06d}"

    async def async_handler(self, request: httpx.Request) -> httpx.Response:
        """``handler``, after ``before_request``, which a test uses to slow or pause Stripe."""
        if self.before_request is not None:
            await self.before_request(request)
        return self.handler(request)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_next:
            return httpx.Response(self.fail_next.pop(0), json={"error": {"message": "Stripe is unwell"}})
        path = urlsplit(str(request.url)).path
        if self.fail_session_creates and request.method == "POST" and path == "/v1/checkout/sessions":
            self.fail_session_creates -= 1
            return httpx.Response(400, json={"error": {"message": "Stripe is unwell"}})
        form = dict(parse_qsl(request.content.decode())) if request.method == "POST" else {}
        query = dict(parse_qsl(urlsplit(str(request.url)).query))
        self.forms.append(form)
        key = request.headers.get("Idempotency-Key")
        if request.method == "POST" and key is not None and key in self.in_flight:
            return httpx.Response(
                409,
                json={"error": {"type": "idempotency_error", "code": "idempotency_key_in_use", "message": "In use"}},
            )
        if request.method == "POST" and key is not None and key in self.idempotent:
            earlier, response = self.idempotent[key]
            if earlier != form:
                return httpx.Response(400, json={"error": {"type": "idempotency_error", "message": "Keys reused"}})
            return httpx.Response(200, json=response)
        if request.method == "POST" and path.startswith("/v1/checkout/sessions/") and path.endswith("/expire"):
            return self._expire(path.split("/")[-2])
        body = self._route(request.method, path, form, query)
        if body is None:
            return httpx.Response(404, json={"error": {"type": "invalid_request_error", "message": "No such object"}})
        if request.method == "POST" and key is not None:
            self.idempotent[key] = (form, body)
        return httpx.Response(200, json=body)

    def _route(self, method: str, path: str, form: dict[str, str], query: dict[str, str]) -> dict[str, Any] | None:
        parts = path.strip("/").split("/")
        if method == "POST" and path == "/v1/customers":
            customer = {"id": self._id("cus"), "object": "customer", "email": form.get("email")}
            self.customers[customer["id"]] = customer
            return customer
        if method == "POST" and path == "/v1/checkout/sessions":
            return self._create_session(form)
        if method == "GET" and parts[:3] == ["v1", "checkout", "sessions"] and len(parts) == 4:
            found = self.sessions.get(parts[3])
            return self._view_session(found, query) if found is not None else None
        if method == "GET" and path == "/v1/checkout/sessions":
            rows = list(self.sessions.values())
            if "payment_intent" in query:
                rows = [row for row in rows if row["payment_intent"] == query["payment_intent"]]
            if "customer" in query:
                rows = [row for row in rows if row["customer"] == query["customer"]]
            if "status" in query:
                rows = [row for row in rows if row["status"] == query["status"]]
            if "created[gte]" in query:
                rows = [row for row in rows if row["created"] >= int(query["created[gte]"])]
            return self._list(sorted(rows, key=lambda row: row["created"], reverse=True), query)
        if method == "GET" and parts[:2] == ["v1", "refunds"] and len(parts) == 3:
            return self.refunds.get(parts[2])
        if method == "GET" and path == "/v1/refunds":
            rows = list(self.refunds.values())
            if "charge" in query:
                rows = [row for row in rows if row["charge"] == query["charge"]]
            return self._list(rows, query)
        if method == "GET" and parts[:2] == ["v1", "charges"] and len(parts) == 3:
            return self.charges.get(parts[2])
        if method == "GET" and parts[:3] == ["v1", "radar", "early_fraud_warnings"] and len(parts) == 4:
            return self.warnings.get(parts[3])
        if method == "GET" and path == "/v1/radar/early_fraud_warnings":
            rows = sorted(self.warnings.values(), key=lambda row: row["created"], reverse=True)
            return self._list(rows, query)
        if method == "GET" and parts[:2] == ["v1", "disputes"] and len(parts) == 3:
            return self.disputes.get(parts[2])
        if method == "GET" and path == "/v1/disputes":
            rows = list(self.disputes.values())
            if "created[gte]" in query:
                rows = [row for row in rows if row["created"] >= int(query["created[gte]"])]
            return self._list(sorted(rows, key=lambda row: row["created"], reverse=True), query)
        return None

    def _expire(self, session_id: str) -> httpx.Response:
        """Stripe expires only an open session, and refuses one that is paid or already expired."""
        session = self.sessions.get(session_id)
        if session is None:
            return httpx.Response(404, json={"error": {"type": "invalid_request_error", "message": "No such session"}})
        if session["status"] != "open":
            message = 'Only Checkout Sessions with a status in ["open"] can be expired.'
            return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": message}})
        session["status"] = "expired"
        return httpx.Response(200, json=session)

    def _list(self, rows: list[dict[str, Any]], query: dict[str, str]) -> dict[str, Any]:
        expanded = [self._view_session(row, query) if row.get("object") == "checkout.session" else row for row in rows]
        if "starting_after" in query:
            ids = [row["id"] for row in expanded]
            expanded = expanded[ids.index(query["starting_after"]) + 1 :] if query["starting_after"] in ids else []
        limit = int(query.get("limit", "10"))
        return {"object": "list", "data": expanded[:limit], "has_more": len(expanded) > limit}

    def _view_session(self, session: dict[str, Any], query: dict[str, str]) -> dict[str, Any]:
        view = dict(session)
        # A list expands ``data.x`` where a retrieve expands ``x``.
        expands = {value.removeprefix("data.") for name, value in query.items() if name.startswith("expand[")}
        if "payment_intent.latest_charge" in expands and view["payment_intent"]:
            charge = next(
                (row for row in self.charges.values() if row["payment_intent"] == view["payment_intent"]), None
            )
            view["payment_intent"] = {"id": view["payment_intent"], "latest_charge": charge}
        if "invoice" in expands and view.get("invoice"):
            view["invoice"] = {
                "id": view["invoice"],
                "number": "NR-0001",
                "hosted_invoice_url": "https://invoice.stripe.com/i/1",
                "invoice_pdf": "https://invoice.stripe.com/i/1.pdf",
            }
        return view

    def _create_session(self, form: dict[str, str]) -> dict[str, Any]:
        session_id = self._id("cs")
        subtotal = sum(
            int(value) * int(form.get(name.replace("[price_data][unit_amount]", "[quantity]"), "1"))
            for name, value in form.items()
            if name.startswith("line_items[") and name.endswith("[price_data][unit_amount]")
        )
        session = {
            "id": session_id,
            "object": "checkout.session",
            "mode": form["mode"],
            "status": "open",
            "payment_status": "unpaid",
            "livemode": self.livemode,
            "currency": form["line_items[0][price_data][currency]"],
            "amount_subtotal": subtotal,
            "amount_total": subtotal,
            "total_details": {"amount_tax": 0},
            "customer": form["customer"],
            "client_reference_id": form["client_reference_id"],
            "metadata": {
                name[len("metadata[") : -1]: value for name, value in form.items() if name.startswith("metadata[")
            },
            "payment_intent": None,
            "invoice": None,
            "invoice_creation": {"enabled": form.get("invoice_creation[enabled]") == "true"},
            "created": next(self._clock),
            "expires_at": int(form["expires_at"]),
            "url": f"https://checkout.stripe.test/c/pay/{session_id}",
        }
        self.sessions[session_id] = session
        return session

    def pay(self, session_id: str, *, tax: int = 0, card: str | None = None) -> dict[str, Any]:
        """The customer pays: the session completes with a payment, charge, invoice and receipt.

        ``card`` is the card's fingerprint; by default each payment uses a card of its own.
        """
        session = self.sessions[session_id]
        payment_intent = self._id("pi")
        charge_id = self._id("ch")
        charge = {
            "id": charge_id,
            "object": "charge",
            "payment_intent": payment_intent,
            "amount": session["amount_subtotal"] + tax,
            "amount_refunded": 0,
            "disputed": False,
            "receipt_url": f"https://pay.stripe.com/receipts/{payment_intent}",
            "payment_method_details": {"type": "card", "card": {"fingerprint": card or f"fp_{charge_id}"}},
        }
        self.charges[charge["id"]] = charge
        session.update(
            status="complete",
            payment_status="paid",
            payment_intent=payment_intent,
            amount_total=session["amount_subtotal"] + tax,
            total_details={"amount_tax": tax},
            invoice=self._id("in") if session["invoice_creation"]["enabled"] else None,
        )
        return session

    def charge_for(self, session_id: str) -> dict[str, Any]:
        payment_intent = self.sessions[session_id]["payment_intent"]
        return next(row for row in self.charges.values() if row["payment_intent"] == payment_intent)

    def refund(self, session_id: str, amount: int, *, status: str = "succeeded") -> dict[str, Any]:
        charge = self.charge_for(session_id)
        refund = {
            "id": self._id("re"),
            "object": "refund",
            "amount": amount,
            "charge": charge["id"],
            "payment_intent": charge["payment_intent"],
            "status": status,
            "livemode": self.livemode,
            "created": next(self._clock),
        }
        self.refunds[refund["id"]] = refund
        if status not in ("failed", "canceled"):
            charge["amount_refunded"] += amount
        return refund

    def fail_refund(self, refund_id: str) -> None:
        refund = self.refunds[refund_id]
        refund["status"] = "failed"
        self.charges[refund["charge"]]["amount_refunded"] -= refund["amount"]

    def dispute(self, session_id: str) -> dict[str, Any]:
        charge = self.charge_for(session_id)
        charge["disputed"] = True
        created = next(self._clock)
        dispute = {
            "id": self._id("dp"),
            "object": "dispute",
            "livemode": self.livemode,
            "amount": charge["amount"],
            "charge": charge["id"],
            "payment_intent": charge["payment_intent"],
            "created": created,
            # Stripe withdraws the disputed amount as the dispute opens.
            "balance_transactions": [{"amount": -charge["amount"], "created": created}],
        }
        self.disputes[dispute["id"]] = dispute
        return dispute

    def early_fraud_warning(self, session_id: str, *, fraud_type: str = "stolen_card") -> dict[str, Any]:
        charge = self.charge_for(session_id)
        warning = {
            "id": self._id("issfr"),
            "object": "radar.early_fraud_warning",
            "livemode": self.livemode,
            "actionable": True,
            "charge": charge["id"],
            "payment_intent": charge["payment_intent"],
            "fraud_type": fraud_type,
            "created": next(self._clock),
        }
        self.warnings[warning["id"]] = warning
        return warning

    def reinstate(self, dispute: dict[str, Any]) -> None:
        dispute["balance_transactions"].append({"amount": dispute["amount"], "created": next(self._clock)})

    def event(self, event_type: str, obj: dict[str, Any], *, created: int | None = None) -> dict[str, Any]:
        return {
            "id": f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "type": event_type,
            "livemode": self.livemode,
            "created": created if created is not None else int(time.time()),
            "data": {"object": obj},
        }

    def posts(self, path: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.method == "POST" and request.url.path == path]

    def posts_ending(self, suffix: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.method == "POST" and request.url.path.endswith(suffix)]


# One tier wide enough that no test here meets a purchase limit; test_purchase_limits.py covers the ladder.
UNLIMITED_TIERS = '[{"settled": "0", "per_purchase": "500", "window": "1000000"}]'


@pytest.fixture
def stripe_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Purchases on, with no service fee so a test's amounts are the credits; ``service_fee_on`` adds it.

    Purchase limits are as good as off: ``limits_on`` puts the default ladder back.
    """
    monkeypatch.setenv("NORTHROUTER_PURCHASE_TIERS", UNLIMITED_TIERS)
    monkeypatch.setenv("NORTHROUTER_STRIPE_SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("NORTHROUTER_STRIPE_FEE_PERCENT", "0")
    monkeypatch.setenv("NORTHROUTER_STRIPE_FEE_FIXED_CAD", "0")
    monkeypatch.setenv("NORTHROUTER_STRIPE_INVOICE_CREATION", "true")
    monkeypatch.setenv("NORTHROUTER_STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("NORTHROUTER_STRIPE_PURCHASES_ENABLED", "true")
    monkeypatch.setenv("NORTHROUTER_BILLING_URL", BILLING_URL)
    monkeypatch.setattr(stripe_client_module, "_RETRY_DELAYS", (0.0, 0.0))
    configure_from_environment()


@pytest.fixture
def service_fee_on(stripe_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Purchases on with the default service fee and no invoices, as a deployment runs them."""
    for name in (
        "NORTHROUTER_STRIPE_FEE_PERCENT",
        "NORTHROUTER_STRIPE_FEE_FIXED_CAD",
        "NORTHROUTER_STRIPE_INVOICE_CREATION",
    ):
        monkeypatch.delenv(name)
    configure_from_environment()


@pytest.fixture
def fake() -> FakeStripe:
    return FakeStripe()


def _fake_client(fake: FakeStripe) -> StripeClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.async_handler))
    return StripeClient(SECRET_KEY, current_settings().stripe_api_version, http=http, base_url="https://stripe.test")


def _app(db: AsyncSession, fake: FakeStripe | None) -> FastAPI:
    app = FastAPI()
    app.state.container = build_container("northrouter_billing.overlay:register")
    for router in (billing_router, credit_router, stripe_router, purchase_limit_router):
        app.include_router(router, prefix="/api/v1")

    @app.exception_handler(TenancyError)
    async def _handle_tenancy_error(_request: Any, exc: TenancyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    async def _override_db() -> Any:
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_config] = lambda: GatewayConfig(master_key="master-secret-token")
    if fake is not None:
        app.dependency_overrides[stripe_client] = lambda: (
            _fake_client(fake) if current_settings().stripe_secret_key else None
        )
    return app


def _client(db: AsyncSession, fake: FakeStripe | None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(db, fake)), base_url="http://test")


async def _signed_in(db: AsyncSession, user: TenancyUser, fake: FakeStripe | None) -> httpx.AsyncClient:
    token = f"session-{uuid.uuid4().hex}"
    db.add(
        DashboardSession(
            user_id=user.id, token_hash=hash_session_token(token), expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
    )
    await db.commit()
    client = _client(db, fake)
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client


async def _owner(
    db: AsyncSession, *, verified: bool = True, role: str = "owner", purchases_allowed: bool = True
) -> tuple[uuid.UUID, TenancyUser]:
    """A member of a new organization. Its purchases are allowed unless ``purchases_allowed`` is false."""
    org_id, user, _workspace, _key = await seed_tenancy_org(db, role=role)
    if verified:
        user.email_verified_at = datetime.now(UTC)
    # Set explicitly either way: the column default is on, and a false case must not rely on it.
    (await NorthRouterBillingAdapter(db).ensure_org(org_id)).purchases_allowed = purchases_allowed
    await db.commit()
    return org_id, user


def _signature(payload: bytes, secret: str = WEBHOOK_SECRET, *, at: int | None = None) -> str:
    timestamp = int(time.time()) if at is None else at
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


async def _deliver(client: httpx.AsyncClient, event: dict[str, Any], *, secret: str = WEBHOOK_SECRET) -> httpx.Response:
    payload = json.dumps(event).encode()
    return await client.post(
        f"{BASE}/stripe/webhook", content=payload, headers={"Stripe-Signature": _signature(payload, secret)}
    )


async def _buy(client: httpx.AsyncClient, amount: str = "50", key: str | None = None) -> dict[str, Any]:
    response = await client.post(
        f"{BASE}/me/checkout-sessions", json={"amount_cad": amount, "idempotency_key": key or uuid.uuid4().hex}
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _balance(db: AsyncSession, org_id: uuid.UUID) -> Decimal:
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None
    return Decimal(org.balance)


async def _paid_purchase(
    db: AsyncSession, fake: FakeStripe, *, amount: str = "50", tax: int = 0
) -> tuple[uuid.UUID, TenancyUser, httpx.AsyncClient, str]:
    org_id, owner = await _owner(db)
    client = await _signed_in(db, owner, fake)
    session_id = (await _buy(client, amount))["id"]
    fake.pay(session_id, tax=tax)
    assert (
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    ).status_code == 200
    return org_id, owner, client, session_id


# Settings and the client


def test_purchases_need_the_key_and_a_webhook_secret() -> None:
    base = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}
    with pytest.raises(ValueError, match="NORTHROUTER_STRIPE_PURCHASES_ENABLED needs"):
        load_settings(
            {**base, "NORTHROUTER_STRIPE_PURCHASES_ENABLED": "true", "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY}
        )
    with pytest.raises(ValueError, match="whsec_"):
        load_settings({**base, "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY, "NORTHROUTER_STRIPE_WEBHOOK_SECRET": "x"})
    with pytest.raises(ValueError, match="needs NORTHROUTER_STRIPE_SECRET_KEY"):
        load_settings({**base, "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET})
    keyed = load_settings(
        {**base, "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY, "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET}
    )
    assert not keyed.purchases_enabled, "a key alone (for exchange rates) must not open purchases"
    purchases = {
        **base,
        "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY,
        "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "NORTHROUTER_STRIPE_PURCHASES_ENABLED": "true",
    }
    with pytest.raises(ValueError, match="NORTHROUTER_STRIPE_MAX_PURCHASE_CAD must not be above NORTHROUTER_MAX_GRANT"):
        load_settings({**purchases, "NORTHROUTER_MAX_GRANT": "100"})
    assert load_settings({**purchases, "NORTHROUTER_MAX_GRANT": "500"}).purchases_enabled
    assert load_settings({**base, "NORTHROUTER_MAX_GRANT": "100"}).max_grant == Decimal("100"), (
        "without purchases the purchase range does not matter"
    )
    on = load_settings(
        {
            **base,
            "NORTHROUTER_STRIPE_SECRET_KEY": "rk_live_abc",
            "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "NORTHROUTER_STRIPE_WEBHOOK_SECRET_PREVIOUS": PREVIOUS_WEBHOOK_SECRET,
            "NORTHROUTER_STRIPE_PURCHASES_ENABLED": "yes",
        }
    )
    assert on.purchases_enabled and on.stripe_livemode
    assert on.stripe_webhook_secrets == (WEBHOOK_SECRET, PREVIOUS_WEBHOOK_SECRET)
    rendered = repr(on)
    assert WEBHOOK_SECRET not in rendered and PREVIOUS_WEBHOOK_SECRET not in rendered and "rk_live_abc" not in rendered


def test_parameters_are_flattened_the_way_stripe_reads_them() -> None:
    assert encode_form({"a": 1, "b": {"c": [{"d": "x"}, {"d": True}]}, "skip": None, "expand": ["one", "two"]}) == [
        ("a", "1"),
        ("b[c][0][d]", "x"),
        ("b[c][1][d]", "true"),
        ("expand[0]", "one"),
        ("expand[1]", "two"),
    ]


@pytest.mark.asyncio
async def test_the_client_pins_the_version_retries_safely_and_keeps_the_key_out_of_errors(
    stripe_on: None, fake: FakeStripe
) -> None:
    client = _fake_client(fake)
    fake.fail_next = [500]
    created = await client.post("/v1/customers", {"name": "Org"}, idempotency_key="k1")
    assert created["id"].startswith("cus_")
    assert len(fake.posts("/v1/customers")) == 2, "a keyed POST is retried after a 5xx"
    assert {request.headers["Stripe-Version"] for request in fake.requests} == {current_settings().stripe_api_version}
    assert {request.headers["Idempotency-Key"] for request in fake.requests} == {"k1"}

    fake.fail_next = [500]
    with pytest.raises(StripeError):
        await client.post("/v1/customers", {"name": "Org"})
    assert len(fake.posts("/v1/customers")) == 3, "an unkeyed POST is never retried"

    with pytest.raises(StripeError) as missing:
        await client.get("/v1/refunds/re_nope")
    assert missing.value.status == 404
    assert SECRET_KEY not in str(missing.value) and SECRET_KEY not in repr(client)


# Webhook signatures


def test_a_signature_is_checked_against_each_secret_and_the_clock() -> None:
    payload = b'{"id":"evt_1"}'
    now = int(time.time())
    verify_signature(payload, _signature(payload, at=now), (WEBHOOK_SECRET,), now=now)
    verify_signature(
        payload,
        _signature(payload, PREVIOUS_WEBHOOK_SECRET, at=now),
        (WEBHOOK_SECRET, PREVIOUS_WEBHOOK_SECRET),
        now=now,
    )
    for header, secrets, at in (
        (_signature(payload, "whsec_other", at=now), (WEBHOOK_SECRET,), now),
        (_signature(payload, at=now - 301), (WEBHOOK_SECRET,), now),
        (_signature(payload + b" ", at=now), (WEBHOOK_SECRET,), now),
        ("t=abc,v1=00", (WEBHOOK_SECRET,), now),
        ("", (WEBHOOK_SECRET,), now),
        (_signature(payload, at=now), (), now),
    ):
        with pytest.raises(SignatureError):
            verify_signature(payload, header, secrets, now=at)


# Dark until configured


@pytest.mark.asyncio
async def test_without_stripe_configured_every_stripe_route_is_dark(db: AsyncSession) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, None) as client:
        config = (await client.get(f"{BASE}/me/config")).json()
        assert config["purchases_enabled"] is False and config["can_purchase"] is False
        assert config["purchase_blocked_reason"] == "unavailable"
        checkout = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "k" * 16}
        )
        webhook = await client.post(f"{BASE}/stripe/webhook", content=b"{}")
        purchases = await client.get(f"{BASE}/me/purchases")
    assert (checkout.status_code, webhook.status_code, purchases.status_code) == (404, 404, 404)


# Purchases per organization


@pytest.mark.asyncio
async def test_a_new_organization_defaults_to_allowing_purchases(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    """Purchases opened across the board (nr_0016): a fresh billing row starts allowed."""
    org_id, _user, _workspace, _key = await seed_tenancy_org(db, role="owner")
    org = await NorthRouterBillingAdapter(db).ensure_org(org_id)
    await db.commit()
    assert org.purchases_allowed is True


@pytest.mark.asyncio
async def test_an_organization_with_no_billing_row_is_refused(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    """Fail-closed stays: an organization never provisioned (no `nr_orgs` row) cannot buy."""
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    owner.email_verified_at = datetime.now(UTC)
    await db.commit()
    async with await _signed_in(db, owner, fake) as client:
        config = (await client.get(f"{BASE}/me/config")).json()
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
    assert config["purchases_enabled"] is True and config["can_purchase"] is False
    assert config["purchase_blocked_reason"] == "not_allowed"
    assert refused.status_code == 404
    assert not fake.requests, "a refused organization's checkout never reaches Stripe"
    assert await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id)) is None


@pytest.mark.asyncio
async def test_stopping_and_starting_an_organizations_purchases(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db, purchases_allowed=False)
    async with await _signed_in(db, owner, fake) as client:
        config = (await client.get(f"{BASE}/me/config")).json()
        # The deployment's switch stays on, so the dashboard still reads purchase history.
        assert config["purchases_enabled"] is True and config["can_purchase"] is False
        assert config["purchase_blocked_reason"] == "not_allowed"
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
        assert refused.status_code == 404
        assert not fake.requests, "a refused organization's checkout never reaches Stripe"
        # A dashboard session cannot allow its own organization.
        own = await client.put(f"{BASE}/orgs/{org_id}/purchases", json={"allowed": True})
        assert own.status_code in (401, 403)

        allowed = await client.put(f"{BASE}/orgs/{org_id}/purchases", json={"allowed": True}, headers=SERVICE)
        assert allowed.status_code == 200, allowed.text
        assert allowed.json() == {"organization_id": str(org_id), "purchases_allowed": True}
        account = (await client.get(f"{BASE}/orgs/{org_id}/account", headers=SERVICE)).json()
        assert account["purchases_allowed"] is True
        assert (await client.get(f"{BASE}/me/config")).json()["can_purchase"] is True
        session_id = (await _buy(client, "10"))["id"]

        # Stopping purchases refuses new checkouts only: a checkout already started is still
        # credited, and the history, receipts and invoices stay readable.
        stopped = await client.put(f"{BASE}/orgs/{org_id}/purchases", json={"allowed": False}, headers=SERVICE)
        assert stopped.json()["purchases_allowed"] is False
        config = (await client.get(f"{BASE}/me/config")).json()
        assert config["purchases_enabled"] is True and config["can_purchase"] is False
        assert config["purchase_blocked_reason"] == "not_allowed"
        again = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
        assert again.status_code == 404
        fake.pay(session_id)
        confirmed = await client.get(f"{BASE}/me/checkout-sessions/{session_id}")
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "paid"
        listed = (await client.get(f"{BASE}/me/purchases")).json()["data"]
        assert [row["id"] for row in listed] == [session_id]
        receipt = await client.get(f"{BASE}/me/purchases/{session_id}/receipt")
        assert receipt.status_code == 302
    assert await _balance(db, org_id) == Decimal("10")


@pytest.mark.asyncio
async def test_stopping_one_organization_leaves_the_others_open(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    allowed_org, _allowed_owner = await _owner(db)
    other_org, other_owner = await _owner(db, purchases_allowed=False)
    # It has a billing row already, stopped by an operator: a row that says no, not a missing row.
    assert not (await NorthRouterBillingAdapter(db).ensure_org(other_org)).purchases_allowed
    await db.commit()
    assert allowed_org != other_org
    async with await _signed_in(db, other_owner, fake) as client:
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
        account = (await client.get(f"{BASE}/orgs/{other_org}/account", headers=SERVICE)).json()
    assert refused.status_code == 404
    assert account["purchases_allowed"] is False


# Checkout


@pytest.mark.asyncio
async def test_checkout_asks_stripe_for_a_card_payment_in_cad_with_tax_invoice_and_return_links(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        assert (await client.get(f"{BASE}/me/config")).json()["can_purchase"] is True
        created = await _buy(client, "25", key="dashboard-key-0001")
    assert created["url"].startswith("https://checkout.stripe.test/")
    form = fake.forms[-1]
    assert form["mode"] == "payment" and form["payment_method_types[0]"] == "card"
    assert form["line_items[0][price_data][currency]"] == "cad"
    # One credit per unit at $1.00, so Checkout and the receipt read "North Router credits × 25".
    assert form["line_items[0][price_data][unit_amount]"] == "100" and form["line_items[0][quantity]"] == "25"
    assert form["line_items[0][price_data][product_data][name]"] == "North Router credits"
    assert form["line_items[0][price_data][product_data][description]"].startswith("25 credits for ")
    assert "Canadian dollar" not in form["line_items[0][price_data][product_data][description]"]
    assert form["line_items[0][price_data][tax_behavior]"] == "exclusive"
    assert "line_items[1][price_data][unit_amount]" not in form, "no service fee line when the fee is 0"
    assert form["metadata[organization_id]"] == str(org_id) == form["client_reference_id"]
    assert form["metadata[credits]"] == "25.00" and form["metadata[user_id]"] == str(owner.id)
    assert form["payment_intent_data[metadata][organization_id]"] == str(org_id)
    assert form["automatic_tax[enabled]"] == "true" and form["invoice_creation[enabled]"] == "true"
    assert form["billing_address_collection"] == "required"
    assert form["success_url"] == f"{BILLING_URL}?checkout=success&session_id={{CHECKOUT_SESSION_ID}}"
    assert form["cancel_url"] == f"{BILLING_URL}?checkout=cancelled"
    assert int(form["expires_at"]) - time.time() > 30 * 60
    key = fake.posts("/v1/checkout/sessions")[-1].headers["Idempotency-Key"]
    assert key.endswith(f":{owner.id}:dashboard-key-0001"), "the client's key is scoped to its organization and person"
    row = await db.get(NrStripeCheckout, created["id"])
    assert row is not None and row.credits == Decimal("25") and row.amount_minor == 2500


# The service fee


@pytest.mark.parametrize(
    ("credits", "fee", "subtotal"),
    [("5", "0.66", "5.66"), ("10", "0.91", "10.91"), ("25", "1.67", "26.67"), ("100", "5.48", "105.48")],
)
def test_the_service_fee_is_the_default_stripe_fees_grossed_up_for_tax(credits: str, fee: str, subtotal: str) -> None:
    settings = load_settings({"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN})
    # The fixed part is the C$0.30 card fee plus C$0.07 for Radar.
    assert (settings.stripe_fee_percent, settings.stripe_fee_fixed) == (Decimal("4.2"), Decimal("0.37"))
    quote = quote_purchase(Decimal(credits), settings)
    assert (quote.credits, quote.service_fee, quote.subtotal) == (Decimal(credits), Decimal(fee), Decimal(subtotal))


def test_north_router_keeps_at_least_the_credits_whatever_the_tax_rate() -> None:
    settings = load_settings({"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN})
    cent = Decimal("0.01")
    percent = settings.stripe_fee_percent / 100
    stripe_tax = Decimal("0.005")
    # Every cent from 5 to 500: the amounts that come out a cent short are scattered.
    for credits in (Decimal(cents) / 100 for cents in range(500, 50001)):
        quote = quote_purchase(credits, settings)
        # Every Canadian rate, from none to HST at 15%.
        for rate in ("0", "0.05", "0.11", "0.12", "0.13", "0.14", "0.14975", "0.15"):
            tax = (quote.subtotal * Decimal(rate)).quantize(cent, rounding=ROUND_HALF_UP)
            total = quote.subtotal + tax
            # Stripe may round the card fee and the Stripe Tax fee as one, or each to the cent on its own.
            as_one = (total * percent + settings.stripe_fee_fixed).quantize(cent, rounding=ROUND_HALF_UP)
            card = (total * (percent - stripe_tax) + settings.stripe_fee_fixed).quantize(cent, rounding=ROUND_HALF_UP)
            separately = card + (total * stripe_tax).quantize(cent, rounding=ROUND_HALF_UP)
            for stripe_keeps in (as_one, separately):
                kept = total - tax - stripe_keeps
                assert kept >= credits, (credits, rate, quote)
                # Beyond the credits it keeps the tax allowance it did not need and up to three cents of rounding.
                assert kept - credits <= percent * Decimal("0.15") * quote.subtotal + 3 * cent, (credits, rate)


def test_the_service_fee_follows_its_settings_and_whether_tax_is_collected() -> None:
    base = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}
    untaxed = load_settings({**base, "NORTHROUTER_STRIPE_AUTOMATIC_TAX": "false"})
    assert quote_purchase(Decimal("5"), untaxed).subtotal == Decimal("5.62")
    domestic = load_settings({**base, "NORTHROUTER_STRIPE_FEE_PERCENT": "3.4"})
    assert quote_purchase(Decimal("5"), domestic).subtotal == Decimal("5.60")
    free = load_settings({**base, "NORTHROUTER_STRIPE_FEE_PERCENT": "0", "NORTHROUTER_STRIPE_FEE_FIXED_CAD": "0"})
    assert quote_purchase(Decimal("5"), free).service_fee == Decimal("0")
    for name, value in (
        ("NORTHROUTER_STRIPE_FEE_PERCENT", "21"),
        ("NORTHROUTER_STRIPE_FEE_PERCENT", "-1"),
        ("NORTHROUTER_STRIPE_FEE_FIXED_CAD", "0.305"),
        ("NORTHROUTER_STRIPE_FEE_FIXED_CAD", "6"),
    ):
        with pytest.raises(ValueError, match=name):
            load_settings({**base, name: value})


def test_invoices_are_off_unless_switched_on() -> None:
    base = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}
    assert load_settings(base).stripe_invoice_creation is False
    assert load_settings({**base, "NORTHROUTER_STRIPE_INVOICE_CREATION": "true"}).stripe_invoice_creation is True


@pytest.mark.asyncio
async def test_checkout_charges_the_credits_and_the_service_fee_on_two_lines_and_credits_only_the_credits(
    service_fee_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        config = (await client.get(f"{BASE}/me/config")).json()
        quoted = (await client.get(f"{BASE}/me/purchase-quote", params={"amount_cad": "5"})).json()
        session_id = (await _buy(client, "5"))["id"]
        form = fake.forms[-1]
        fake.pay(session_id, tax=74)
        confirmed = (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).json()
        (row,) = (await client.get(f"{BASE}/me/purchases")).json()["data"]
        invoice = await client.get(f"{BASE}/me/purchases/{session_id}/invoice")
    assert config["invoices_enabled"] is False
    assert config["service_fee"] == {"percent": "4.2", "fixed": "0.37", "tax_allowance_percent": "15"}
    assert config["preset_quotes"][0] == {"credits": "10.00", "service_fee": "0.91", "subtotal": "10.91"}
    assert quoted == {"currency": "CAD", "credits": "5.00", "service_fee": "0.66", "subtotal": "5.66"}
    assert form["line_items[0][price_data][unit_amount]"] == "100" and form["line_items[0][quantity]"] == "5"
    assert form["line_items[0][price_data][product_data][name]"] == "North Router credits"
    assert form["line_items[1][price_data][unit_amount]"] == "66" and form["line_items[1][quantity]"] == "1"
    assert form["line_items[1][price_data][product_data][name]"] == "Service fee"
    assert "line_items[1][price_data][product_data][description]" not in form
    assert form["line_items[1][price_data][tax_behavior]"] == "exclusive"
    assert form["metadata[credits]"] == "5.00" and form["metadata[service_fee]"] == "0.66"
    assert "invoice_creation[enabled]" not in form
    checkout = await db.get(NrStripeCheckout, session_id)
    assert checkout is not None and checkout.credits == Decimal("5") and checkout.amount_minor == 566
    assert confirmed["status"] == "paid" and await _balance(db, org_id) == Decimal("5")
    payment = await db.get(NrStripePayment, session_id)
    assert payment is not None and (payment.amount_subtotal_minor, payment.amount_total_minor) == (566, 640)
    assert (row["credits"], row["service_fee"], row["amount_subtotal"], row["amount_total"]) == (
        "5.00",
        "0.66",
        "5.66",
        "6.40",
    )
    assert row["invoice_url"] is None and row["invoice_pdf"] is None and row["invoice_number"] is None
    assert invoice.status_code == 404


@pytest.mark.asyncio
async def test_a_full_refund_of_a_purchase_with_a_service_fee_takes_back_every_credit(
    service_fee_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="5", tax=74)
    async with aclosing(client):
        half = fake.refund(session_id, 315)
        await _deliver(client, fake.event("refund.created", half))
        # 3.15 of the 6.40 paid, fee and tax included, bought 3.15 / 6.40 of the 5 credits.
        assert await _balance(db, org_id) == Decimal("2.539062")
        rest = fake.refund(session_id, 325)
        await _deliver(client, fake.event("refund.created", rest))
    assert await _balance(db, org_id) == Decimal("0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata", "problem"),
    [
        ({"service_fee": "0.50"}, "do not match the amount charged before tax"),
        ({"service_fee": "-0.66", "credits": "6.32"}, "metadata is incomplete"),
        # Credits moved into the fee's place still add up, but not to the checkout that was recorded.
        ({"service_fee": "0.00", "credits": "5.66"}, "credits do not match its recorded checkout"),
    ],
)
async def test_a_session_whose_service_fee_does_not_add_up_credits_nothing(
    service_fee_on: None, db: AsyncSession, fake: FakeStripe, metadata: dict[str, str], problem: str
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "5"))["id"]
    paid = fake.pay(session_id)
    outcome = await fulfil_session(db, current_settings(), {**paid, "metadata": {**paid["metadata"], **metadata}})
    assert outcome.status == "rejected" and problem in (outcome.detail or "")
    assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0


@pytest.mark.asyncio
async def test_a_purchase_quote_is_checked_like_a_purchase(
    service_fee_on: None, db: AsyncSession, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_id, member = await _owner(db, role="member")
    async with await _signed_in(db, member, fake) as client:
        ok = await client.get(f"{BASE}/me/purchase-quote", params={"amount_cad": "25"})
        low = await client.get(f"{BASE}/me/purchase-quote", params={"amount_cad": "1"})
        odd = await client.get(f"{BASE}/me/purchase-quote", params={"amount_cad": "5.001"})
        monkeypatch.setenv("NORTHROUTER_STRIPE_PURCHASES_ENABLED", "false")
        configure_from_environment()
        off = await client.get(f"{BASE}/me/purchase-quote", params={"amount_cad": "25"})
    assert ok.status_code == 200 and ok.json()["subtotal"] == "26.67"
    assert (low.status_code, odd.status_code, off.status_code) == (422, 422, 404)
    assert len(fake.requests) == 0, "a quote never asks Stripe"


@pytest.mark.asyncio
async def test_a_double_click_makes_one_session_and_a_second_purchase_reuses_the_customer(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        first = await _buy(client, "10", key="same-key-123")
        again = await _buy(client, "10", key="same-key-123")
        different = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "25", "idempotency_key": "same-key-123"}
        )
        second = await _buy(client, "100")
    assert first["id"] == again["id"]
    assert different.status_code == 409
    assert "different amount" in different.json()["detail"]
    assert second["id"] != first["id"]
    assert len(fake.customers) == 1
    assert len((await db.scalars(select(NrStripeCheckout))).all()) == 2


@pytest.mark.asyncio
async def test_a_second_admin_can_buy_after_the_first_admins_first_checkout_failed(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    _org, admin, _workspace, _key = await seed_tenancy_org(db, org_id=org_id, role="admin")
    admin.email_verified_at = datetime.now(UTC)
    # Its billing row already exists (free credit, say), so a rollback keeps the organization's key.
    await NorthRouterBillingAdapter(db).ensure_org(org_id)
    await db.commit()
    # Stripe makes the owner's customer, then refuses the session: the customer row rolls back.
    fake.fail_session_creates = 1
    async with await _signed_in(db, owner, fake) as client:
        failed = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
    assert failed.status_code == 502
    assert len(fake.customers) == 1
    # The route's rollback expired the shared session's objects.
    await db.refresh(owner)
    await db.refresh(admin)
    # The admin's first purchase sends their own email; under one key per organization Stripe refused it.
    async with await _signed_in(db, admin, fake) as client:
        bought = await _buy(client, "10")
    assert bought["url"]
    assert len(fake.customers) == 2
    async with await _signed_in(db, owner, fake) as client:
        await _buy(client, "10")
    assert len(fake.customers) == 2
    assert len((await db.scalars(select(NrStripeCustomer))).all()) == 1


class _Later(datetime):
    """``datetime`` with the clock moved on, as a retry seconds or minutes later sees it."""

    shift = timedelta(0)

    @classmethod
    def now(cls, tz: Any = None) -> "_Later":
        return super().now(tz) + cls.shift


@pytest.mark.asyncio
async def test_a_retry_after_a_delay_gets_the_same_session_without_asking_stripe_again(
    stripe_on: None, db: AsyncSession, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    _org_id, owner = await _owner(db)
    monkeypatch.setattr(purchases_module, "datetime", _Later)
    async with await _signed_in(db, owner, fake) as client:
        first = await _buy(client, "10", key="retry-key-123")
        # Stripe would refuse the key now: the request's expiry time has moved on with the clock.
        monkeypatch.setattr(_Later, "shift", timedelta(seconds=5))
        again = await _buy(client, "10", key="retry-key-123")
        monkeypatch.setattr(_Later, "shift", timedelta(minutes=20))
        later = await _buy(client, "10", key="retry-key-123")
    assert first == again == later
    assert len(fake.posts("/v1/checkout/sessions")) == 1


@pytest.mark.asyncio
async def test_a_repeated_key_is_refused_once_its_session_has_expired_or_been_paid(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        expiring = await _buy(client, "10", key="expiring-key-1")
        row = await db.get(NrStripeCheckout, expiring["id"])
        assert row is not None
        row.expires_at = datetime.now(UTC) + timedelta(minutes=1)
        await db.commit()
        expired = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "expiring-key-1"}
        )

        paid = await _buy(client, "10", key="paid-key-0001")
        fake.pay(paid["id"])
        assert (await client.get(f"{BASE}/me/checkout-sessions/{paid['id']}")).json()["status"] == "paid"
        repeat = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "paid-key-0001"}
        )
    assert expired.status_code == 409 and "expired" in expired.json()["detail"]
    assert repeat.status_code == 409 and "already paid" in repeat.json()["detail"]
    assert len(fake.posts("/v1/checkout/sessions")) == 2


@pytest.mark.asyncio
async def test_a_key_stripe_still_holds_for_a_request_in_flight_is_a_409(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        await _buy(client, "10", key="other-key-0001")  # creates the billing row the Stripe key names
        org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id))
        assert org is not None
        # The first request under this key is still being processed by Stripe.
        fake.in_flight.add(f"nr-checkout:{org.id}:{owner.id}:in-flight-key")
        response = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "in-flight-key"}
        )
    assert response.status_code == 409
    assert "already being started" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_key_whose_session_was_never_recorded_asks_for_a_new_purchase(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        # Stripe made the session, but recording it failed; the retry's expiry time differs.
        await _buy(client, "10", key="unrecorded-key")
        await db.execute(delete(NrStripeCheckout))
        await db.commit()
        fake.idempotent = {key: ({}, body) for key, (_form, body) in fake.idempotent.items()}
        response = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "unrecorded-key"}
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "This purchase could not be started. Start a new purchase."


@pytest.mark.asyncio
@pytest.mark.parametrize("amount", ["4", "501", "10.50", "10.001", "abc", "NaN", "-10"])
async def test_amounts_outside_the_purchase_range_are_refused(
    stripe_on: None, db: AsyncSession, fake: FakeStripe, amount: str
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        response = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": amount, "idempotency_key": uuid.uuid4().hex}
        )
    assert response.status_code == 422
    assert not fake.posts("/v1/checkout/sessions")


@pytest.mark.asyncio
async def test_members_and_unverified_addresses_cannot_buy(stripe_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    _org_id, member = await _owner(db, role="member")
    _org_id2, unverified = await _owner(db, verified=False)
    async with await _signed_in(db, member, fake) as client:
        assert (await client.get(f"{BASE}/me/config")).json()["purchase_blocked_reason"] == "not_a_manager"
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "k" * 16}
        )
        assert refused.status_code == 403
    async with await _signed_in(db, unverified, fake) as client:
        assert (await client.get(f"{BASE}/me/config")).json()["purchase_blocked_reason"] == "email_unverified"
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "k" * 16}
        )
        assert refused.status_code == 403
    assert not fake.posts("/v1/checkout/sessions")


@pytest.mark.asyncio
async def test_a_suspended_organization_cannot_buy_until_it_is_active_again(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    org = await NorthRouterBillingAdapter(db, current_settings()).ensure_org(org_id)
    org.status = "suspended"
    await db.commit()
    async with await _signed_in(db, owner, fake) as client:
        config = (await client.get(f"{BASE}/me/config")).json()
        assert config["can_purchase"] is False and config["purchase_blocked_reason"] == "suspended"
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": "k" * 16}
        )
        assert refused.status_code == 403 and "suspended" in refused.json()["detail"]
        assert not fake.posts("/v1/checkout/sessions")

        org.status = "active"
        await db.commit()
        assert (await client.get(f"{BASE}/me/config")).json()["can_purchase"] is True
        await _buy(client, "10", key="k" * 16)


@pytest.mark.asyncio
async def test_checkout_creation_is_rate_limited_per_person(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        for _ in range(10):
            await _buy(client, "10")
        limited = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "10", "idempotency_key": uuid.uuid4().hex}
        )
    assert limited.status_code == 429


# Fulfilment


@pytest.mark.asyncio
async def test_returning_from_a_paid_checkout_credits_once_and_never_the_tax(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "50"))["id"]
        pending = (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).json()
        assert pending["status"] == "open" and pending["credits"] == "50.000000"
        fake.pay(session_id, tax=650)
        confirmed = (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).json()
        again = (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).json()
        delivered = await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    assert confirmed == {"id": session_id, "status": "paid", "credits": "50.000000", "balance_after": "50.000000"}
    assert again["status"] == "paid"
    assert delivered.json()["outcome"] == "applied"
    assert await _balance(db, org_id) == Decimal("50")
    grants = (await db.scalars(select(NrLedgerEntry).where(NrLedgerEntry.type == "grant"))).all()
    assert len(grants) == 1 and grants[0].description == "Credit purchase (Stripe)"
    payment = await db.get(NrStripePayment, session_id)
    assert payment is not None and payment.amount_total_minor == 5650 and payment.credits_granted == Decimal("50")
    [added] = (await db.scalars(select(NrNotification).where(NrNotification.kind == "credits_added"))).all()
    assert added.dedupe_key == f"credits_added:{session_id}"
    assert json.loads(added.payload_json) == {
        "credits": "50.000000",
        "balance": "50.000000",
        "checkout_session": session_id,
    }


@pytest.mark.asyncio
async def test_another_organizations_checkout_is_not_found(stripe_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    _org_a, owner_a = await _owner(db)
    _org_b, owner_b = await _owner(db)
    async with await _signed_in(db, owner_a, fake) as client:
        session_id = (await _buy(client))["id"]
    fake.pay(session_id)
    async with await _signed_in(db, owner_b, fake) as client:
        assert (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).status_code == 404
        assert (await client.get(f"{BASE}/me/checkout-sessions/cs_test_unknown")).status_code == 404
    assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0


@pytest.mark.asyncio
async def test_a_checkout_stripe_does_not_have_is_not_found_rather_than_stripe_down(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        other_mode = (await _buy(client))["id"]
        row = await db.get(NrStripeCheckout, other_mode)
        assert row is not None
        row.livemode = True
        await db.commit()
        asked = len(fake.requests)
        assert (await client.get(f"{BASE}/me/checkout-sessions/{other_mode}")).status_code == 404
        assert len(fake.requests) == asked, "a checkout from the other mode is not looked up in Stripe"

        missing = (await _buy(client))["id"]
        del fake.sessions[missing]
        response = await client.get(f"{BASE}/me/checkout-sessions/{missing}")
    assert (response.status_code, response.json()["detail"]) == (404, "Purchase not found")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"currency": "usd"}, "currency"),
        ({"amount_subtotal": 4999}, "do not match"),
        ({"metadata": {"organization_id": "x", "credits": "50.00"}, "client_reference_id": "x"}, "metadata"),
        ({"livemode": True}, "livemode"),
    ],
)
async def test_a_session_that_does_not_add_up_credits_nothing(
    stripe_on: None, db: AsyncSession, fake: FakeStripe, change: dict[str, Any], problem: str
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
    session = {**fake.pay(session_id), **change}
    outcome = await fulfil_session(db, current_settings(), session)
    assert outcome.status == "rejected" and problem in (outcome.detail or "")
    assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0


@pytest.mark.asyncio
async def test_only_a_session_with_a_matching_recorded_checkout_is_credited(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    other_org, _other_owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
    paid = fake.pay(session_id)
    elsewhere = str(other_org)
    cases = [
        # Made outside North Router (a Payment Link, the Stripe Dashboard) with our metadata.
        ({"id": "cs_test_unrecorded"}, "no checkout was recorded"),
        (
            {"client_reference_id": elsewhere, "metadata": {**paid["metadata"], "organization_id": elsewhere}},
            "different organization",
        ),
    ]
    for change, problem in cases:
        outcome = await fulfil_session(db, current_settings(), {**paid, **change})
        assert outcome.status == "rejected" and problem in (outcome.detail or ""), change
    checkout = await db.get(NrStripeCheckout, session_id)
    assert checkout is not None
    checkout.amount_minor = 4000
    outcome = await fulfil_session(db, current_settings(), paid)
    assert outcome.status == "rejected" and "does not match its recorded checkout" in (outcome.detail or "")
    assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0
    alerts = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
    assert {alert.dedupe_key for alert in alerts} == {
        "operator:not-credited:cs_test_unrecorded",
        f"operator:not-credited:{session_id}",
    }
    assert await _balance(db, org_id) == Decimal("0")


@pytest.mark.asyncio
async def test_a_paid_purchase_is_credited_after_the_grant_limit_is_lowered_during_checkout(
    stripe_on: None, db: AsyncSession, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "50"))["id"]
        monkeypatch.setenv("NORTHROUTER_MAX_GRANT", "10")
        monkeypatch.setenv("NORTHROUTER_STRIPE_MAX_PURCHASE_CAD", "10")
        monkeypatch.setenv("NORTHROUTER_STRIPE_PRESETS_CAD", "10")
        configure_from_environment()
        delivered = await _deliver(client, fake.event("checkout.session.completed", fake.pay(session_id)))
    assert delivered.json()["outcome"] == "applied"
    assert await _balance(db, org_id) == Decimal("50")
    assert await db.get(NrStripePayment, session_id) is not None
    assert not (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()


@pytest.mark.asyncio
async def test_a_rejected_grant_records_no_payment_for_a_refund_to_reverse(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
        fake.pay(session_id)
        # The purchase's grant key already holds something else, so its grant is refused.
        await apply_grant(
            db,
            organization_id=org_id,
            amount=Decimal("1"),
            idempotency_key=f"stripe:cs:{session_id}",
            reason="Something else",
            principal="test",
            settings=current_settings(),
        )
        await db.commit()
        delivered = await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
        assert delivered.json()["outcome"] == "ignored"
        assert await db.get(NrStripePayment, session_id, populate_existing=True) is None
        checkout = await db.get(NrStripeCheckout, session_id, populate_existing=True)
        assert checkout is not None and checkout.fulfilled_at is None

        refund_event = fake.event("refund.created", fake.refund(session_id, 2500))
        assert (await _deliver(client, refund_event)).status_code == 200
        reconciled = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
    assert reconciled["drift"] == [{"checkout_session": session_id, "problem": "paid but not credited"}]
    alert = await db.scalar(
        select(NrNotification).where(NrNotification.dedupe_key == f"operator:not-credited:{session_id}")
    )
    assert alert is not None and json.loads(alert.payload_json)["title"] == "A paid purchase was not credited"
    drift = await db.scalar(select(NrNotification).where(NrNotification.dedupe_key.startswith("operator:drift:")))
    assert drift is not None
    for sent in (alert, drift):
        # Both point the operator at reconcile, never at a manual grant reconcile would repeat.
        lines = json.loads(sent.payload_json)["lines"]
        assert lines[-len(NOT_CREDITED_ADVICE) :] == list(NOT_CREDITED_ADVICE)
        assert not any("grant the credits" in line or "by hand" in line for line in lines)
    recorded = await db.get(NrStripeEvent, refund_event["id"], populate_existing=True)
    assert recorded is not None and recorded.detail == "refund is not for a North Router credit purchase"
    assert await _balance(db, org_id) == Decimal("1"), "the refund takes back nothing that was never granted"


# Webhook


@pytest.mark.asyncio
async def test_the_webhook_rejects_bad_signatures_and_dedupes_events(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
        fake.pay(session_id)
        event = fake.event("checkout.session.completed", fake.sessions[session_id])
        forged = await _deliver(client, event, secret="whsec_forged")
        assert forged.status_code == 400
        assert await db.get(NrStripeEvent, event["id"]) is None
        first = await _deliver(client, event)
        replay = await _deliver(client, event)
        twin = await _deliver(client, fake.event("checkout.session.async_payment_succeeded", fake.sessions[session_id]))
        unknown = await _deliver(client, fake.event("customer.updated", {"id": "cus_x"}))
    assert first.json() == {"received": True, "outcome": "applied"}
    assert replay.json() == {"received": True, "duplicate": True}
    assert twin.status_code == 200
    assert unknown.json()["outcome"] == "ignored"
    assert await _balance(db, org_id) == Decimal("50")
    recorded = await db.get(NrStripeEvent, event["id"])
    assert recorded is not None and recorded.outcome == "applied" and recorded.object_id == session_id


@pytest.mark.asyncio
async def test_the_previous_webhook_secret_is_accepted_during_rotation(
    stripe_on: None, monkeypatch: pytest.MonkeyPatch, db: AsyncSession, fake: FakeStripe
) -> None:
    monkeypatch.setenv("NORTHROUTER_STRIPE_WEBHOOK_SECRET_PREVIOUS", PREVIOUS_WEBHOOK_SECRET)
    configure_from_environment()
    async with _client(db, fake) as client:
        response = await _deliver(
            client, fake.event("customer.updated", {"id": "cus_x"}), secret=PREVIOUS_WEBHOOK_SECRET
        )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_an_event_from_the_other_mode_is_recorded_and_ignored(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
        fake.pay(session_id)
        event = {**fake.event("checkout.session.completed", fake.sessions[session_id]), "livemode": True}
        response = await _deliver(client, event)
    assert response.json()["outcome"] == "ignored"
    assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0


@pytest.mark.asyncio
async def test_a_failed_event_answers_500_is_recorded_and_applies_on_retry(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client))["id"]
        fake.pay(session_id)
        event = fake.event("checkout.session.completed", fake.sessions[session_id])
        fake.fail_next = [500, 500, 500]
        failed = await _deliver(client, event)
        assert failed.status_code == 500
        recorded = await db.get(NrStripeEvent, event["id"], populate_existing=True)
        assert recorded is not None and recorded.outcome == "failed"
        assert await db.scalar(select(func.count()).select_from(NrGrantEvent)) == 0
        retried = await _deliver(client, event)
    assert retried.json()["outcome"] == "applied"
    assert await _balance(db, org_id) == Decimal("50")


# Refunds


@pytest.mark.asyncio
async def test_a_partial_refund_takes_back_its_share_of_credits_tax_included(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="50", tax=650)
    async with aclosing(client):
        refund = fake.refund(session_id, 2825)  # half of the C$56.50 paid
        first = await _deliver(client, fake.event("refund.created", refund))
        twin = await _deliver(client, fake.event("charge.refunded", fake.charge_for(session_id)))
        updated = await _deliver(client, fake.event("refund.updated", refund))
    assert first.json()["outcome"] == "applied"
    assert twin.status_code == 200 and updated.status_code == 200
    assert await _balance(db, org_id) == Decimal("25")
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None and payment.credits_reversed == Decimal("25")
    refunds = (await db.scalars(select(NrLedgerEntry).where(NrLedgerEntry.type == "refund"))).all()
    assert [(entry.amount, entry.description) for entry in refunds] == [(Decimal("-25"), "Refund (Stripe)")]


@pytest.mark.asyncio
async def test_repeated_refunds_never_take_back_more_than_was_bought_and_may_go_negative(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="10")
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id))
    assert org is not None
    await post_ledger(db, org_id=org.id, entry_type="consume", amount=Decimal("8"), ref="spend-1")
    await db.commit()
    async with aclosing(client):
        for amount in (600, 600):  # C$12 of refunds against a C$10 purchase
            await _deliver(client, fake.event("refund.created", fake.refund(session_id, amount)))
    assert await _balance(db, org_id) == Decimal("-8")
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None and payment.credits_reversed == Decimal("10")


@pytest.mark.asyncio
async def test_a_failed_refund_restores_its_credits_in_either_order(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="40")
    async with aclosing(client):
        refund = fake.refund(session_id, 1000)
        await _deliver(client, fake.event("refund.created", refund))
        assert await _balance(db, org_id) == Decimal("30")
        fake.fail_refund(refund["id"])
        await _deliver(client, fake.event("refund.failed", refund))
        await _deliver(client, fake.event("refund.updated", refund))
        assert await _balance(db, org_id) == Decimal("40")

        late = fake.refund(session_id, 1000)
        fake.fail_refund(late["id"])
        await _deliver(client, fake.event("refund.failed", late))
        await _deliver(client, fake.event("refund.created", late))
    assert await _balance(db, org_id) == Decimal("40"), "a refund that failed before it was seen takes nothing"
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None and payment.credits_reversed == Decimal("0")


@pytest.mark.asyncio
async def test_a_refund_that_arrives_before_the_completion_credits_then_reverses(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "20"))["id"]
        fake.pay(session_id)
        refund = fake.refund(session_id, 2000)
        await _deliver(client, fake.event("refund.created", refund))
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    assert await _balance(db, org_id) == Decimal("0")
    entries = (await db.scalars(select(NrLedgerEntry).order_by(NrLedgerEntry.created_at))).all()
    assert [entry.type for entry in entries] == ["grant", "refund"]


# Disputes


@pytest.mark.asyncio
async def test_a_dispute_removes_the_credits_and_suspends_until_funds_are_reinstated(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="30")
    dispute = fake.dispute(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=int(time.time()) - 60))
        org = await db.scalar(
            select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True)
        )
        assert org is not None and org.status == "suspended" and await _balance(db, org_id) == Decimal("0")
        during = (await client.get(f"{BASE}/me/purchases")).json()["data"][0]["status"]
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=int(time.time()) - 59))
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute))
        # Stripe keeps charge.disputed true after a won dispute; the purchase reads as paid again.
        after = (await client.get(f"{BASE}/me/purchases")).json()["data"][0]["status"]
    assert (during, after) == ("disputed", "paid")
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None and org.status == "active"
    assert await _balance(db, org_id) == Decimal("30")
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None and not payment.disputed and payment.credits_reversed == Decimal("0")
    [alert] = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
    assert alert.dedupe_key == f"operator:dispute:{dispute['id']}:withdrawn"
    assert "Credits removed: 30.000000" in json.loads(alert.payload_json)["lines"]


@pytest.mark.asyncio
async def test_reconcile_applies_a_dispute_and_its_reinstatement_the_webhook_missed(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="30")

    async def status() -> str:
        org = await db.scalar(
            select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True)
        )
        assert org is not None
        return org.status

    async with aclosing(client):
        dispute = fake.dispute(session_id)
        first = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        assert first["disputes_applied"] == 1 and first["drift"] == [] and first["failures"] == []
        assert await status() == "suspended" and await _balance(db, org_id) == Decimal("0")
        again = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        assert again["disputes_applied"] == 0

        fake.reinstate(dispute)
        won = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        assert won["disputes_applied"] == 1
        assert await status() == "active" and await _balance(db, org_id) == Decimal("30")
        settled = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        assert settled["disputes_applied"] == 0

        # Withdrawn and reinstated with both events missed: nothing to undo, so no suspension churn.
        _org2, _owner2, client2, other = await _paid_purchase(db, fake, amount="20")
        async with aclosing(client2):
            fake.reinstate(fake.dispute(other))
            quiet = (await client2.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        assert quiet["disputes_applied"] == 0 and quiet["failures"] == []


@pytest.mark.asyncio
async def test_a_reinstatement_seen_first_makes_the_late_withdrawal_a_no_op(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="30")
    dispute = fake.dispute(session_id)
    now = int(time.time())
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute, created=now))
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=now - 30))
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None and org.status == "active"
    assert await _balance(db, org_id) == Decimal("30")


@pytest.mark.asyncio
async def test_a_closed_dispute_does_not_lift_a_suspension_it_did_not_cause(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="30")
    dispute = fake.dispute(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=int(time.time()) - 120))
        operator = await client.post(
            f"{BASE}/orgs/{org_id}/status",
            json={"status": "suspended", "reason": "Fraud review", "effective_at": datetime.now(UTC).isoformat()},
            headers=SERVICE,
        )
        assert operator.json()["applied"] is True
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute))
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None and org.status == "suspended" and org.suspend_reason == "Fraud review"
    assert await _balance(db, org_id) == Decimal("30"), "the credits still come back"


async def _org_row(db: AsyncSession, org_id: uuid.UUID) -> NrOrg:
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None
    return org


@pytest.mark.asyncio
async def test_a_dispute_neither_takes_over_nor_lifts_an_earlier_operator_suspension(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    now = int(time.time())
    fraud_review = {
        "status": "suspended",
        "reason": "Fraud review",
        "effective_at": datetime.fromtimestamp(now - 3600, UTC).isoformat(),
    }
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="30")
    first_seen, _owner2, client2, other = await _paid_purchase(db, fake, amount="20")
    async with aclosing(client), aclosing(client2):
        for suspended in (org_id, first_seen):
            assert (await client.post(f"{BASE}/orgs/{suspended}/status", json=fraud_review, headers=SERVICE)).json()[
                "applied"
            ] is True
        dispute = fake.dispute(session_id)
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=now - 60))
        during = await _org_row(db, org_id)
        assert (during.status, during.suspend_reason) == ("suspended", "Fraud review")
        assert await _balance(db, org_id) == Decimal("0")
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute, created=now))

        # The same when the reinstatement is the first event seen.
        await _deliver(client2, fake.event("charge.dispute.funds_reinstated", fake.dispute(other), created=now))
    for suspended, credits in ((org_id, "30"), (first_seen, "20")):
        org = await _org_row(db, suspended)
        assert (org.status, org.suspend_reason) == ("suspended", "Fraud review")
        assert await _balance(db, suspended) == Decimal(credits), "the credits still come back"
    [alert] = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
    assert (
        "Organization suspended: no, it was already suspended (Fraud review)" in json.loads(alert.payload_json)["lines"]
    )


@pytest.mark.asyncio
async def test_winning_one_dispute_keeps_the_suspension_while_another_is_open(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, first = await _paid_purchase(db, fake, amount="30")
    now = int(time.time())
    async with aclosing(client):
        second = (await _buy(client, "20"))["id"]
        await _deliver(client, fake.event("checkout.session.completed", fake.pay(second)))
        first_dispute, second_dispute = fake.dispute(first), fake.dispute(second)
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", first_dispute, created=now - 120))
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", second_dispute, created=now - 60))
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", second_dispute, created=now - 30))
        assert (await _org_row(db, org_id)).status == "suspended", "the first dispute is still open"
        assert await _balance(db, org_id) == Decimal("20")
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", first_dispute, created=now))
    assert (await _org_row(db, org_id)).status == "active"
    assert await _balance(db, org_id) == Decimal("50")


# Purchases and reconcile


@pytest.mark.asyncio
async def test_purchases_are_read_from_stripe_with_receipt_invoice_and_refund_status(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="50", tax=650)
    fake.refund(session_id, 1000)
    async with aclosing(client):
        listed = (await client.get(f"{BASE}/me/purchases")).json()
    assert listed["next_cursor"] is None
    (row,) = listed["data"]
    assert row["id"] == session_id and row["status"] == "partially_refunded"
    assert (row["amount_subtotal"], row["amount_tax"], row["amount_total"], row["amount_refunded"]) == (
        "50.00",
        "6.50",
        "56.50",
        "10.00",
    )
    assert row["credits"] == "50.00" and row["currency"] == "CAD"
    assert row["receipt_url"].startswith("https://pay.stripe.com/receipts/")
    assert row["invoice_pdf"].endswith(".pdf") and row["invoice_number"] == "NR-0001"


@pytest.mark.asyncio
async def test_a_purchase_in_credit_activity_opens_its_receipt_and_invoice_from_stripe(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="50")
    await grant_funds(
        org_id,
        GrantRequest(amount="5", idempotency_key="goodwill", reason="Goodwill"),
        db,
        "service",
        current_settings(),
    )
    await db.commit()
    async with aclosing(client):
        rows = (await client.get(f"{BASE}/me/ledger")).json()["data"]
        assert {row["description"]: row["purchase_id"] for row in rows} == {
            "Credit purchase (Stripe)": session_id,
            "Goodwill": None,
        }
        receipt = await client.get(f"{BASE}/me/purchases/{session_id}/receipt")
        invoice = await client.get(f"{BASE}/me/purchases/{session_id}/invoice")
        assert receipt.status_code == 302 and receipt.headers["location"] == fake.charge_for(session_id)["receipt_url"]
        assert invoice.status_code == 302 and invoice.headers["location"].endswith(".pdf")
        assert receipt.headers["cache-control"] == "no-store"

        fake.sessions[session_id]["invoice"] = None
        missing = await client.get(f"{BASE}/me/purchases/{session_id}/invoice")
        assert missing.status_code == 404 and missing.text.startswith("No invoice was issued")
        fake.fail_next.append(400)
        down = await client.get(f"{BASE}/me/purchases/{session_id}/receipt")
        assert down.status_code == 502 and "Stripe could not be reached" in down.text
        assert (await client.get(f"{BASE}/me/purchases/cs_test_unknown/receipt")).status_code == 404
        assert (await client.get(f"{BASE}/me/purchases/{session_id}/statement")).status_code == 422

        # Only Stripe's own pages are followed, as the dashboard's links require.
        fake.charge_for(session_id)["receipt_url"] = "https://receipts.example.com/r/1"
        elsewhere = await client.get(f"{BASE}/me/purchases/{session_id}/receipt")
        assert elsewhere.status_code == 404 and elsewhere.text.startswith("Stripe has no receipt")

        # These reads dial Stripe, and the confirmation can credit a purchase: no access tokens.
        stripe_calls = len(fake.requests)
        token = {"Authorization": "Bearer otari-pat-0123456789abcdef"}
        for path in (f"/me/checkout-sessions/{session_id}", "/me/purchases", f"/me/purchases/{session_id}/receipt"):
            refused_token = await client.get(f"{BASE}{path}", headers=token)
            assert refused_token.status_code == 403, path
            assert refused_token.json()["detail"] == "Access tokens cannot use this endpoint"
        assert len(fake.requests) == stripe_calls

    _other_org, stranger = await _owner(db)
    async with aclosing(await _signed_in(db, stranger, fake)) as other:
        refused = await other.get(f"{BASE}/me/purchases/{session_id}/receipt")
    assert refused.status_code == 404 and refused.text == "This purchase was not found."


@pytest.mark.asyncio
async def test_reconcile_credits_what_the_webhook_missed_and_reports_drift(
    stripe_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        missed = (await _buy(client, "15"))["id"]
        fake.pay(missed)
        refund = fake.refund(missed, 500)
        assert (await client.post(f"{BASE}/stripe/reconcile")).status_code == 401
        first = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        clean = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        payment = await db.get(NrStripePayment, missed, populate_existing=True)
        assert payment is not None
        payment.credits_reversed = Decimal("1")
        await db.commit()
        drifted = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
    assert (first["fulfilled"], first["refunds_applied"], first["drift"], first["failures"]) == (1, 1, [], [])
    assert await _balance(db, org_id) == Decimal("10")
    assert (clean["fulfilled"], clean["refunds_applied"], clean["drift"]) == (0, 0, [])
    assert drifted["drift"] == [
        {
            "checkout_session": missed,
            "problem": "credits reversed do not match the amount refunded",
            "expected_reversed": "5.000000",
            "reversed": "1.000000",
        }
    ]
    assert refund["id"] in {entry.source_ref for entry in (await db.scalars(select(NrGrantEvent))).all()}
    alert = await db.scalar(
        select(NrNotification).where(NrNotification.dedupe_key.startswith(f"operator:drift:{missed}:"))
    )
    assert alert is not None and json.loads(alert.payload_json)["title"] == "Credits and Stripe disagree"
    assert json.loads(alert.payload_json)["lines"][-1].endswith("then grant or reverse the difference by hand.")
    # Drift found again on the next run is the same alert, not a new one.
    assert (
        await db.scalar(select(func.count()).select_from(NrNotification).where(NrNotification.kind == "operator_alert"))
        == 1
    )


# PostgreSQL


@pytest.mark.asyncio
async def test_pg_the_webhook_and_the_confirm_racing_credit_once(
    stripe_on: None, pg_session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe
) -> None:
    async with pg_session_factory() as setup:
        org_id, owner = await _owner(setup)
        async with await _signed_in(setup, owner, fake) as client:
            session_id = (await _buy(client, "75"))["id"]
        fake.pay(session_id)
        token = f"session-{uuid.uuid4().hex}"
        setup.add(
            DashboardSession(
                user_id=owner.id,
                token_hash=hash_session_token(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await setup.commit()

    async def confirm() -> int:
        async with pg_session_factory() as db, _client(db, fake) as client:
            client.cookies.set(SESSION_COOKIE_NAME, token)
            return (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).status_code

    async def webhook() -> int:
        async with pg_session_factory() as db, _client(db, fake) as client:
            return (
                await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
            ).status_code

    results = await asyncio.gather(confirm(), webhook(), confirm(), webhook())
    assert results == [200, 200, 200, 200]
    async with pg_session_factory() as check:
        assert await _balance(check, org_id) == Decimal("75")
        grants = await check.scalar(
            select(func.count()).select_from(NrLedgerEntry).where(NrLedgerEntry.type == "grant")
        )
        assert grants == 1


async def _session_token(db: AsyncSession, user: TenancyUser) -> str:
    token = f"session-{uuid.uuid4().hex}"
    db.add(
        DashboardSession(
            user_id=user.id, token_hash=hash_session_token(token), expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
    )
    await db.commit()
    return token


async def _start_checkout(
    session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe, token: str
) -> httpx.Response:
    """Start a checkout on its own connection, as a separate request would."""
    async with session_factory() as db, _client(db, fake) as client:
        client.cookies.set(SESSION_COOKIE_NAME, token)
        return await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "25", "idempotency_key": uuid.uuid4().hex}
        )


@pytest.mark.asyncio
async def test_pg_checkouts_started_together_stay_within_the_hourly_limit(
    stripe_on: None, pg_session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe
) -> None:
    async with pg_session_factory() as setup:
        org_id, owner = await _owner(setup)
        org = await NorthRouterBillingAdapter(setup, current_settings()).ensure_org(org_id)
        now = datetime.now(UTC)
        for n in range(CHECKOUTS_PER_USER_PER_HOUR - 1):
            setup.add(
                NrStripeCheckout(
                    session_id=f"cs_test_earlier_{n}",
                    org_id=org.id,
                    user_id=owner.id,
                    client_key=f"earlier-{n}",
                    credits=Decimal("25"),
                    amount_minor=2500,
                    livemode=False,
                    url="https://checkout.stripe.com/c/pay/earlier",
                    created_at=now,
                    expires_at=now + timedelta(minutes=31),
                )
            )
        await setup.commit()
        token = await _session_token(setup, owner)

    async def slow_stripe(_request: httpx.Request) -> None:
        # Every start reads the count before any of them has written its row.
        await asyncio.sleep(0.05)

    fake.before_request = slow_stripe
    results = await asyncio.gather(*(_start_checkout(pg_session_factory, fake, token) for _ in range(4)))
    assert sorted(response.status_code for response in results) == [200, 429, 429, 429]


@pytest.mark.asyncio
@pytest.mark.parametrize("billing_row", [True, False], ids=["funded", "first_purchase"])
async def test_pg_inference_billing_does_not_wait_for_a_checkouts_stripe_calls(
    stripe_on: None, pg_session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe, billing_row: bool
) -> None:
    async with pg_session_factory() as setup:
        org_id, owner = await _owner(setup)
        if billing_row:
            await apply_grant(
                setup,
                organization_id=org_id,
                amount=Decimal("10"),
                idempotency_key="seed",
                reason="Seed",
                principal="test",
                settings=current_settings(),
            )
            await setup.commit()
        token = await _session_token(setup, owner)

    stripe_reached = asyncio.Event()
    release = asyncio.Event()

    async def paused_stripe(_request: httpx.Request) -> None:
        stripe_reached.set()
        await release.wait()

    fake.before_request = paused_stripe
    started = asyncio.create_task(_start_checkout(pg_session_factory, fake, token))
    try:
        await asyncio.wait_for(stripe_reached.wait(), 5)
        # The checkout is now inside its Stripe calls, holding its transaction open.
        async with pg_session_factory() as db:
            adapter = NorthRouterBillingAdapter(db, current_settings())
            if billing_row:
                await asyncio.wait_for(adapter.hold(organization_id=org_id, amount=Decimal("1"), hold_id="h-1"), 5)
                await db.commit()
            await asyncio.wait_for(
                adapter.charge(organization_id=org_id, amount=Decimal("1"), billed=None, tools={}), 5
            )
            await db.commit()
    finally:
        release.set()
    assert (await started).status_code == 200


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NORTHROUTER_STRIPE_PRESETS_CAD", "10,25.50,100"),
        ("NORTHROUTER_STRIPE_MIN_PURCHASE_CAD", "5.50"),
        ("NORTHROUTER_STRIPE_MAX_PURCHASE_CAD", "499.99"),
    ],
)
def test_purchase_amounts_are_whole_dollars(name: str, value: str) -> None:
    env = {
        "NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN,
        "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY,
        "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "NORTHROUTER_STRIPE_PURCHASES_ENABLED": "true",
    }
    with pytest.raises(ValueError, match=name):
        load_settings({**env, name: value})
