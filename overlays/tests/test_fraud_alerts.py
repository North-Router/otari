"""Operator alerts about possible card fraud and full purchase windows.

Radar early fraud warnings, a card tied to fraud paying for another organization, and a
purchase filling an organization's window. None of them changes a status or credits. A
recorded early fraud warning holds the organization at the first purchase-limit tier.
"""

from __future__ import annotations

import json
import time
import uuid
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from test_stripe import (
    BASE,
    SERVICE,
    FakeStripe,
    _buy,
    _deliver,
    _owner,
    _signed_in,
    stripe_on,  # noqa: F401 - the fixture purchases_on and limits_on build on
)

from conftest import SERVICE_TOKEN, configure_from_environment
from northrouter_billing import fraud_alerts
from northrouter_billing.fraud_alerts import window_period
from northrouter_billing.models import NrNotification, NrOrg, NrStripeEvent, NrStripePayment
from northrouter_billing.purchases import fulfil_session
from northrouter_billing.settings import current_settings, load_settings


@pytest.fixture
def fake() -> FakeStripe:
    return FakeStripe()


@pytest.fixture
def purchases_on(stripe_on: None) -> None:  # noqa: F811 - the imported fixture
    """Purchases on, as ``stripe_on`` has them: limits as good as off."""


@pytest.fixture
def limits_on(purchases_on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Purchases on with the default tier ladder: $20 per purchase and $40 per 30 days at first."""
    monkeypatch.delenv("NORTHROUTER_PURCHASE_TIERS")
    configure_from_environment()


async def _purchase(
    db: AsyncSession, fake: FakeStripe, *, amount: str = "30", card: str | None = None
) -> tuple[uuid.UUID, httpx.AsyncClient, str]:
    """A new organization's paid, credited purchase, with ``card`` as the card's fingerprint."""
    org_id, owner = await _owner(db)
    client = await _signed_in(db, owner, fake)
    session_id = (await _buy(client, amount))["id"]
    fake.pay(session_id, card=card)
    assert (
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    ).status_code == 200
    return org_id, client, session_id


async def _alerts(db: AsyncSession) -> dict[str, list[str]]:
    """Operator alerts owed, by dedupe key without its ``operator:`` prefix."""
    rows = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
    return {row.dedupe_key.removeprefix("operator:"): json.loads(row.payload_json)["lines"] for row in rows}


async def _org(db: AsyncSession, org_id: uuid.UUID) -> NrOrg:
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None
    return org


async def _payment(db: AsyncSession, session_id: str) -> NrStripePayment:
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None
    return payment


# The card


@pytest.mark.asyncio
async def test_a_purchase_records_the_card_that_paid(purchases_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    _org_id, client, session_id = await _purchase(db, fake, card="fp_alice")
    await client.aclose()
    assert (await _payment(db, session_id)).card_fingerprint == "fp_alice"
    assert await _alerts(db) == {}


# Early fraud warnings


@pytest.mark.asyncio
async def test_an_early_fraud_warning_alerts_the_operator_once_and_keeps_status_and_credits(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, client, session_id = await _purchase(db, fake, amount="30")
    org = await _org(db, org_id)
    org.balance = Decimal("12")  # $18 of it spent
    await db.commit()
    warning = fake.early_fraud_warning(session_id, fraud_type="made_with_stolen_card")
    async with aclosing(client):
        for _ in range(2):
            response = await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))
            assert response.status_code == 200 and response.json()["outcome"] == "applied"
    org = await _org(db, org_id)
    assert (org.status, org.balance) == ("active", Decimal("12"))
    payment = await _payment(db, session_id)
    assert payment.early_fraud_warning_at is not None
    assert payment.early_fraud_warning_at.replace(tzinfo=UTC) == datetime.fromtimestamp(warning["created"], UTC)
    assert not payment.disputed and payment.credits_reversed == 0
    alerts = await _alerts(db)
    lines = alerts[f"early-fraud-warning:{warning['id']}"]
    assert len(alerts) == 1
    assert "Fraud type: made_with_stolen_card" in lines
    assert "Can still be refunded to avoid a dispute: yes" in lines
    assert f"Organization: {org_id} (active)" in lines
    assert "Credits from it still unspent: at most $12" in lines
    assert "This card has not paid for any other organization." in lines
    assert f"- Suspending the organization: POST /orgs/{org_id}/status" in lines
    assert "Purchase limit now: $500 per purchase and $1,000,000 per 30 days." in lines
    assert any(line.startswith("The organization is held at the first tier because") for line in lines)


@pytest.mark.asyncio
async def test_reconcile_applies_an_early_fraud_warning_the_webhook_missed(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake)
    _old_org_id, old_client, old_session_id = await _purchase(db, fake)
    warning = fake.early_fraud_warning(session_id)
    # Older than reconcile's three days: left alone, and its page ends the read.
    fake.early_fraud_warning(old_session_id)["created"] = int(time.time()) - 4 * 86400
    await old_client.aclose()
    async with aclosing(client):
        first = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        again = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
    assert (first["checked_early_fraud_warnings"], first["early_fraud_warnings_applied"]) == (1, 1)
    assert first["failures"] == [] and first["more"] is False
    assert again["early_fraud_warnings_applied"] == 0
    assert (await _payment(db, session_id)).early_fraud_warning_at is not None
    assert (await _payment(db, old_session_id)).early_fraud_warning_at is None
    assert set(await _alerts(db)) == {f"early-fraud-warning:{warning['id']}"}


@pytest.mark.asyncio
async def test_reconcile_without_the_radar_read_reconciles_the_rest_and_reports_it(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake)
    fake.dispute(session_id)
    handler = fake.handler

    def no_radar(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/radar/"):
            fake.requests.append(request)
            return httpx.Response(403, json={"error": {"type": "invalid_request_error", "message": "No permission"}})
        return handler(request)

    fake.handler = no_radar  # type: ignore[method-assign]
    async with aclosing(client):
        body = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
    assert body["disputes_applied"] == 1
    assert body["failures"] == [{"object": "early fraud warnings", "error": "StripeError 403"}]
    assert any(key.startswith("reconcile-failure:early fraud warnings:") for key in await _alerts(db))


@pytest.mark.asyncio
async def test_a_warning_for_a_purchase_not_yet_credited_credits_it_first(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "25"))["id"]
        fake.pay(session_id, card="fp_bob")
        warning = fake.early_fraud_warning(session_id)
        assert (await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))).status_code == 200
    payment = await _payment(db, session_id)
    assert payment.card_fingerprint == "fp_bob" and payment.early_fraud_warning_at is not None
    assert (await _org(db, org_id)).balance == Decimal("25")
    assert f"early-fraud-warning:{warning['id']}" in await _alerts(db)


@pytest.mark.asyncio
async def test_a_warning_about_a_payment_that_is_not_a_credit_purchase_is_recorded_and_not_alerted(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, client, _session_id = await _purchase(db, fake)
    warning = {
        "id": "issfr_test_other",
        "object": "radar.early_fraud_warning",
        "charge": "ch_other",
        "payment_intent": "pi_other",
        "fraud_type": "unauthorized_use_of_card",
        "actionable": True,
        "created": int(time.time()),
    }
    fake.warnings[warning["id"]] = warning
    event = fake.event("radar.early_fraud_warning.created", warning)
    async with aclosing(client):
        assert (await _deliver(client, event)).status_code == 200
    recorded = await db.get(NrStripeEvent, event["id"])
    assert recorded is not None and recorded.detail == "warning is not for a North Router credit purchase"
    assert await _alerts(db) == {}


@pytest.mark.asyncio
async def test_purchases_with_early_fraud_warnings_never_raise_the_limit(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        for _ in range(2):
            session_id = (await _buy(client, "20"))["id"]
            fake.pay(session_id, card="fp_stolen")
            await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
            warning = fake.early_fraud_warning(session_id, fraud_type="made_with_stolen_card")
            await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))
        # Both purchases are old enough to settle; without the warnings they would reach tier 1.
        for payment in (await db.scalars(select(NrStripePayment))).all():
            payment.created_at = datetime.now(UTC) - timedelta(days=15)
        await db.commit()
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert (status["automatic_tier"], status["settled_credits"], status["held_by_fraud_warning"]) == (
            0,
            "0.00",
            True,
        )
        refused = await client.post(
            f"{BASE}/me/checkout-sessions", json={"amount_cad": "80", "idempotency_key": uuid.uuid4().hex}
        )
        assert refused.status_code == 422


# A card shared between organizations


@pytest.mark.asyncio
async def test_a_card_tied_to_a_warning_paying_for_another_organization_alerts_the_operator(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    first_org, first_client, first_session = await _purchase(db, fake, amount="30", card="fp_shared")
    warning = fake.early_fraud_warning(first_session)
    async with aclosing(first_client):
        await _deliver(first_client, fake.event("radar.early_fraud_warning.created", warning))
    _unrelated, unrelated_client, _ = await _purchase(db, fake, amount="10", card="fp_someone_else")
    second_org, second_client, second_session = await _purchase(db, fake, amount="20", card="fp_shared")
    await unrelated_client.aclose()
    await second_client.aclose()
    alerts = await _alerts(db)
    assert set(alerts) == {f"early-fraud-warning:{warning['id']}", f"card-reused:{second_session}"}
    lines = alerts[f"card-reused:{second_session}"]
    assert f"Organization: {second_org}" in lines
    first_payment = await _payment(db, first_session)
    [listed] = [line for line in lines if str(first_org) in line]
    assert f"PaymentIntent {first_payment.payment_intent_id}" in listed
    assert "early fraud warning" in listed
    # The second organization is not suspended or limited: the alert only tells the operator.
    assert (await _org(db, second_org)).status == "active"


@pytest.mark.asyncio
async def test_a_shared_card_with_no_fraud_raises_no_alert_until_a_warning_lists_the_other_organization(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _first_org, first_client, first_session = await _purchase(db, fake, card="fp_family")
    second_org, second_client, second_session = await _purchase(db, fake, card="fp_family")
    await second_client.aclose()
    assert await _alerts(db) == {}
    warning = fake.early_fraud_warning(first_session)
    async with aclosing(first_client):
        await _deliver(first_client, fake.event("radar.early_fraud_warning.created", warning))
    lines = (await _alerts(db))[f"early-fraud-warning:{warning['id']}"]
    second_payment = await _payment(db, second_session)
    assert "The same card also paid for these organizations' purchases:" in lines
    assert any(str(second_org) in line and second_payment.payment_intent_id in line for line in lines)


@pytest.mark.asyncio
async def test_a_dispute_alert_lists_the_card_s_other_organizations(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _first_org, first_client, first_session = await _purchase(db, fake, card="fp_mallory")
    second_org, second_client, _second_session = await _purchase(db, fake, card="fp_mallory")
    await second_client.aclose()
    dispute = fake.dispute(first_session)
    async with aclosing(first_client):
        await _deliver(first_client, fake.event("charge.dispute.funds_withdrawn", dispute))
    lines = (await _alerts(db))[f"dispute:{dispute['id']}:withdrawn"]
    assert any(str(second_org) in line for line in lines)
    # A later purchase with the same card for a third organization is flagged.
    _third_org, third_client, third_session = await _purchase(db, fake, card="fp_mallory")
    await third_client.aclose()
    assert f"card-reused:{third_session}" in await _alerts(db)


@pytest.mark.asyncio
async def test_a_payment_credited_without_its_card_gets_it_from_the_dispute(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake, card="fp_late")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None  # as for a purchase credited before fingerprints were recorded
    await db.commit()
    dispute = fake.dispute(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute))
    assert (await _payment(db, session_id)).card_fingerprint == "fp_late"
    assert any(request.url.path == f"/v1/charges/{dispute['charge']}" for request in fake.requests)


@pytest.mark.asyncio
async def test_a_dispute_is_applied_when_its_charge_cannot_be_read(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, client, session_id = await _purchase(db, fake, amount="20", card="fp_gone")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None  # as for a purchase credited before fingerprints were recorded
    await db.commit()
    dispute = fake.dispute(session_id)
    del fake.charges[dispute["charge"]]  # Stripe answers 404 for the charge
    async with aclosing(client):
        response = await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute))
    assert response.status_code == 200 and response.json()["outcome"] == "applied"
    org = await _org(db, org_id)
    assert (org.status, org.balance) == ("suspended", Decimal("0"))
    payment = await _payment(db, session_id)
    assert payment.disputed and payment.card_fingerprint is None
    lines = (await _alerts(db))[f"dispute:{dispute['id']}:withdrawn"]
    assert "The card that paid is not known, so other organizations it paid for cannot be listed." in lines


@pytest.mark.asyncio
async def test_a_reinstatement_that_arrives_first_still_reads_the_card(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake, card="fp_early")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None  # as for a purchase credited before fingerprints were recorded
    await db.commit()
    dispute = fake.dispute(session_id)
    fake.reinstate(dispute)
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute))
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute))
    payment = await _payment(db, session_id)
    assert payment.card_fingerprint == "fp_early" and payment.dispute_opened_at is not None


@pytest.mark.asyncio
async def test_reconcile_records_a_dispute_opened_and_won_while_both_webhooks_were_missed(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, client, session_id = await _purchase(db, fake, amount="30", card="fp_won")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None
    await db.commit()
    dispute = fake.dispute(session_id)
    fake.reinstate(dispute)
    async with aclosing(client):
        body = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
        again = (await client.post(f"{BASE}/stripe/reconcile", json={}, headers=SERVICE)).json()
    assert body["failures"] == [] and body["disputes_applied"] == 0 and again["failures"] == []
    payment = await _payment(db, session_id)
    assert payment.dispute_opened_at is not None and payment.fraud_recorded_at is not None
    assert not payment.disputed and payment.credits_reversed == 0
    assert payment.card_fingerprint == "fp_won"
    org = await _org(db, org_id)
    assert (org.status, org.balance) == ("active", Decimal("30")), "no credits moved and no suspension"


@pytest.mark.asyncio
async def test_a_card_learned_on_a_later_pass_is_checked_against_fraud_elsewhere(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _first_org, first_client, first_session = await _purchase(db, fake, card="fp_shared")
    warning = fake.early_fraud_warning(first_session)
    async with aclosing(first_client):
        await _deliver(first_client, fake.event("radar.early_fraud_warning.created", warning))
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        session_id = (await _buy(client, "20"))["id"]
        fake.pay(session_id, card="fp_shared")
        # Credited first from a session read without its charge, so the card is not known yet.
        outcome = await fulfil_session(db, current_settings(), fake.sessions[session_id])
        await db.commit()
        assert outcome.granted and (await _payment(db, session_id)).card_fingerprint is None
        assert f"card-reused:{session_id}" not in await _alerts(db)
        # The customer comes back from Stripe: the session is read with its charge.
        assert (await client.get(f"{BASE}/me/checkout-sessions/{session_id}")).status_code == 200
    assert (await _payment(db, session_id)).card_fingerprint == "fp_shared"
    lines = (await _alerts(db))[f"card-reused:{session_id}"]
    assert f"Organization: {org_id}" in lines


@pytest.mark.asyncio
async def test_a_warning_reads_the_card_of_a_payment_credited_without_it(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake, card="fp_warned")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None
    await db.commit()
    warning = fake.early_fraud_warning(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))
    assert (await _payment(db, session_id)).card_fingerprint == "fp_warned"
    assert any(request.url.path == f"/v1/charges/{warning['charge']}" for request in fake.requests)


@pytest.mark.asyncio
async def test_a_warning_is_applied_when_its_charge_cannot_be_read(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, client, session_id = await _purchase(db, fake, card="fp_lost")
    payment = await _payment(db, session_id)
    payment.card_fingerprint = None
    await db.commit()
    warning = fake.early_fraud_warning(session_id)
    del fake.charges[warning["charge"]]  # Stripe answers 404 for the charge
    async with aclosing(client):
        response = await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))
    assert response.status_code == 200 and response.json()["outcome"] == "applied"
    payment = await _payment(db, session_id)
    assert payment.early_fraud_warning_at is not None and payment.card_fingerprint is None
    lines = (await _alerts(db))[f"early-fraud-warning:{warning['id']}"]
    assert "The card that paid is not known, so other organizations it paid for cannot be listed." in lines


@pytest.mark.asyncio
async def test_card_lists_put_fraud_first_then_the_newest_and_say_when_more_are_left_out(
    purchases_on: None, db: AsyncSession, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fraud_alerts, "SAME_CARD_LISTED", 2)
    flagged_org, flagged_client, flagged_session = await _purchase(db, fake, card="fp_many")
    async with aclosing(flagged_client):
        first_warning = fake.early_fraud_warning(flagged_session)
        await _deliver(flagged_client, fake.event("radar.early_fraud_warning.created", first_warning))
    ordinary = []
    for _ in range(3):
        org_id, other, _session = await _purchase(db, fake, card="fp_many")
        await other.aclose()
        ordinary.append(org_id)
    _org_id, client, session_id = await _purchase(db, fake, card="fp_many")
    warning = fake.early_fraud_warning(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("radar.early_fraud_warning.created", warning))
    lines = (await _alerts(db))[f"early-fraud-warning:{warning['id']}"]
    start = lines.index("The same card also paid for these organizations' purchases:")
    listed = lines[start + 1 : start + 4]
    assert listed[0].startswith(f"- Organization {flagged_org}:") and "early fraud warning" in listed[0]
    assert listed[1].startswith(f"- Organization {ordinary[-1]}:"), "then the newest"
    assert listed[2] == "- More purchases with this card are not listed."


@pytest.mark.asyncio
async def test_a_second_warning_names_the_override_in_force_and_no_hold(
    purchases_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, client, session_id = await _purchase(db, fake)
    async with aclosing(client):
        await _deliver(client, fake.event("radar.early_fraud_warning.created", fake.early_fraud_warning(session_id)))
        reviewed = {"per_purchase_max": "100", "window_max": "200", "reason": "Reviewed the warning"}
        url = f"{BASE}/orgs/{org_id}/purchase-limits"
        assert (await client.put(url, json=reviewed, headers=SERVICE)).status_code == 200
        second = fake.early_fraud_warning(session_id)
        await _deliver(client, fake.event("radar.early_fraud_warning.created", second))
    lines = (await _alerts(db))[f"early-fraud-warning:{second['id']}"]
    assert "Purchase limit now: $100 per purchase and $200 per 30 days." in lines
    assert any(line.startswith("This is the operator's override set on") for line in lines)
    assert not any("held at the first tier" in line for line in lines)


# A full purchase window


@pytest.mark.asyncio
async def test_a_purchase_that_fills_the_window_alerts_the_operator_once(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        for amount in ("20", "15"):
            session_id = (await _buy(client, amount))["id"]
            fake.pay(session_id)
            await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
        assert await _alerts(db) == {}, "$5 is still left, the minimum purchase"
        session_id = (await _buy(client, "5"))["id"]
        fake.pay(session_id)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    org = await _org(db, org_id)
    alerts = await _alerts(db)
    period = window_period(datetime.now(UTC), 30)
    assert set(alerts) == {f"limit-reached:{org.id}:{period}"}
    lines = alerts[f"limit-reached:{org.id}:{period}"]
    assert "Limit: tier 0, $20 per purchase and $40 per 30 days" in lines
    assert "Bought in the last 30 days: $40" in lines
    assert f"PUT /orgs/{org_id}/purchase-limits" in lines


@pytest.mark.asyncio
async def test_an_open_checkout_does_not_count_towards_the_limit_alert(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        abandoned = (await _buy(client, "20"))["id"]
        paid = (await _buy(client, "20"))["id"]
        fake.pay(paid)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[paid]))
        assert await _alerts(db) == {}, "$20 is bought; the open checkout may never be paid"
        # It is paid after all: now the window is full, and the alert for this period is still owed.
        fake.pay(abandoned)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[abandoned]))
    org = await _org(db, org_id)
    lines = (await _alerts(db))[f"limit-reached:{org.id}:{window_period(datetime.now(UTC), 30)}"]
    assert "Bought in the last 30 days: $40" in lines


@pytest.mark.asyncio
async def test_the_limit_alert_names_an_override_in_force(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        override = {"per_purchase_max": "30", "window_max": "30", "reason": "Trial customer"}
        url = f"{BASE}/orgs/{org_id}/purchase-limits"
        assert (await client.put(url, json=override, headers=SERVICE)).status_code == 200
        session_id = (await _buy(client, "30"))["id"]
        fake.pay(session_id)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    org = await _org(db, org_id)
    lines = (await _alerts(db))[f"limit-reached:{org.id}:{window_period(datetime.now(UTC), 30)}"]
    assert "Limit: an operator's override, $30 per purchase and $30 per 30 days" in lines


@pytest.mark.asyncio
async def test_limit_alerts_can_be_turned_off(
    limits_on: None, db: AsyncSession, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_PURCHASE_LIMIT_ALERTS", "false")
    configure_from_environment()
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        for amount in ("20", "20"):
            session_id = (await _buy(client, amount))["id"]
            fake.pay(session_id)
            await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    assert await _alerts(db) == {}


def test_limit_alerts_are_on_by_default() -> None:
    base = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}
    assert load_settings(base).purchase_limit_alerts is True
    assert load_settings({**base, "NORTHROUTER_PURCHASE_LIMIT_ALERTS": "false"}).purchase_limit_alerts is False


def test_window_periods_are_whole_runs_of_window_days() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    days = [datetime.fromordinal(start.toordinal() + offset).replace(tzinfo=UTC) for offset in range(61)]
    periods = [window_period(day, 30) for day in days]
    assert len(set(periods)) in (2, 3) and periods == sorted(periods)
    assert all(periods.count(period) <= 30 for period in set(periods))
