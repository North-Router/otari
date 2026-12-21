"""Purchase limits by account history: the tier ladder, the rolling window, promotion, and operator overrides.

Uses the default ladder (placeholders): tier 0 allows 20 per purchase and 40 in the
window, tier 1 needs 20 settled and allows 80 and 200, tier 2 needs 120 and allows 200
and 800, tier 3 needs 600 and allows 800 and 4,000. The deployment ceiling
(``NORTHROUTER_STRIPE_MAX_PURCHASE_CAD``) defaults to 500.
"""

import asyncio
import json
import time
import uuid
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from test_stripe import (
    BASE,
    SERVICE,
    FakeStripe,
    _buy,
    _client,
    _deliver,
    _owner,
    _paid_purchase,
    _session_token,
    _signed_in,
    stripe_on,  # noqa: F401 - a fixture limits_on builds on
)

from conftest import SERVICE_TOKEN, configure_from_environment, seed_tenancy_org
from gateway.models.tenancy import User as TenancyUser
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME
from northrouter_billing.adapter import NorthRouterBillingAdapter
from northrouter_billing.models import NrNotification, NrOrg, NrPurchaseLimitEvent, NrStripeCheckout, NrStripePayment
from northrouter_billing.purchase_limits import PurchaseLimitOverride, automatic_tier, purchase_limit
from northrouter_billing.purchases import fulfil_session
from northrouter_billing.settings import DEFAULT_PURCHASE_TIERS, PurchaseTier, current_settings, load_settings

SECRET_KEY = "sk_test_fake0123456789"
WEBHOOK_SECRET = "whsec_test_current_0123456789"
PURCHASES = {
    "NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN,
    "NORTHROUTER_STRIPE_SECRET_KEY": SECRET_KEY,
    "NORTHROUTER_STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET,
    "NORTHROUTER_STRIPE_PURCHASES_ENABLED": "true",
}


@pytest.fixture
def limits_on(stripe_on: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 - the imported fixture
    """Purchases on, as ``stripe_on`` has them, with the default tier ladder."""
    monkeypatch.delenv("NORTHROUTER_PURCHASE_TIERS")
    configure_from_environment()


@pytest.fixture
def fake() -> FakeStripe:
    return FakeStripe()


async def _org_row(db: AsyncSession, org_id: uuid.UUID) -> NrOrg:
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id).execution_options(populate_existing=True))
    assert org is not None
    return org


async def _payment(
    db: AsyncSession,
    org_id: uuid.UUID,
    credits: str,
    *,
    days_ago: float,
    reversed_credits: str = "0",
    disputed: bool = False,
    dispute_opened: bool = False,
    warned: bool = False,
) -> None:
    """A credited purchase made ``days_ago``, written directly so its age can be chosen."""
    org = await _org_row(db, org_id)
    at = datetime.now(UTC) - timedelta(days=days_ago)
    suffix = uuid.uuid4().hex[:12]
    db.add(
        NrStripePayment(
            checkout_session_id=f"cs_test_{suffix}",
            payment_intent_id=f"pi_test_{suffix}",
            org_id=org.id,
            credits_granted=Decimal(credits),
            credits_reversed=Decimal(reversed_credits),
            amount_total_minor=int(Decimal(credits) * 100),
            amount_subtotal_minor=int(Decimal(credits) * 100),
            currency="CAD",
            livemode=False,
            disputed=disputed,
            dispute_opened_at=at if dispute_opened or disputed else None,
            early_fraud_warning_at=at if warned else None,
            fraud_recorded_at=at if dispute_opened or disputed or warned else None,
            created_at=at,
            updated_at=at,
        )
    )
    await db.commit()


async def _config(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.get(f"{BASE}/me/config")
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _try_buy(client: httpx.AsyncClient, amount: str, key: str | None = None) -> httpx.Response:
    return await client.post(
        f"{BASE}/me/checkout-sessions", json={"amount_cad": amount, "idempotency_key": key or uuid.uuid4().hex}
    )


# Settings


def test_the_default_ladder_and_periods() -> None:
    settings = load_settings(PURCHASES)
    assert settings.purchase_tiers == DEFAULT_PURCHASE_TIERS
    assert [(tier.settled, tier.per_purchase, tier.window) for tier in settings.purchase_tiers] == [
        (Decimal("0"), Decimal("20"), Decimal("40")),
        (Decimal("20"), Decimal("80"), Decimal("200")),
        (Decimal("120"), Decimal("200"), Decimal("800")),
        (Decimal("600"), Decimal("800"), Decimal("4000")),
    ]
    assert (settings.purchase_settle_days, settings.purchase_window_days) == (14, 30)
    assert "purchase_tiers=4" in repr(settings)


def test_a_ladder_can_be_replaced_with_json() -> None:
    settings = load_settings(
        {
            **PURCHASES,
            "NORTHROUTER_PURCHASE_TIERS": json.dumps(
                [
                    {"settled": "0", "per_purchase": "10", "window": "50"},
                    {"settled": "100.50", "per_purchase": "25", "window": "300"},
                ]
            ),
            "NORTHROUTER_PURCHASE_SETTLE_DAYS": "7",
            "NORTHROUTER_PURCHASE_WINDOW_DAYS": "7",
        }
    )
    assert settings.purchase_tiers == (
        PurchaseTier(Decimal("0"), Decimal("10"), Decimal("50")),
        PurchaseTier(Decimal("100.50"), Decimal("25"), Decimal("300")),
    )
    assert (settings.purchase_settle_days, settings.purchase_window_days) == (7, 7)


def _ladder(*tiers: tuple[str, str, str]) -> str:
    return json.dumps([{"settled": a, "per_purchase": b, "window": c} for a, b, c in tiers])


@pytest.mark.parametrize(
    "tiers",
    [
        "not json",
        "{}",
        "[]",
        _ladder(("5", "20", "40")),
        _ladder(("0", "50", "40")),
        _ladder(("0", "20.001", "40")),
        _ladder(("0", "20.50", "40")),
        _ladder(("0", "NaN", "40")),
        '[{"settled": "0", "per_purchase": "20", "window": "40", "extra": 1}]',
        _ladder(("0", "20", "40"), ("0", "20", "40")),
        _ladder(("0", "20", "40"), ("9", "10", "40")),
        _ladder(("0", "20", "40"), ("9", "20", "30")),
        _ladder(("0", "20", "40"), ("1" + "0" * 30, "20", "40")),
    ],
    ids=[
        "not_json",
        "not_a_list",
        "empty",
        "first_not_zero",
        "per_purchase_above_window",
        "below_a_cent",
        "cents_in_a_limit",
        "not_finite",
        "unknown_key",
        "settled_does_not_rise",
        "per_purchase_falls",
        "window_falls",
        "too_long_to_round",
    ],
)
def test_a_ladder_that_does_not_rise_from_zero_is_refused(tiers: str) -> None:
    with pytest.raises(ValueError, match="NORTHROUTER_PURCHASE_TIERS"):
        load_settings({**PURCHASES, "NORTHROUTER_PURCHASE_TIERS": tiers})


@pytest.mark.parametrize("tier", [("0", "-20", "40"), ("0", "0", "40"), ("0", "20", "-40")])
def test_a_ladder_with_no_usable_amounts_is_refused_with_purchases_off(tier: tuple[str, str, str]) -> None:
    with pytest.raises(ValueError, match="NORTHROUTER_PURCHASE_TIERS"):
        load_settings({"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN, "NORTHROUTER_PURCHASE_TIERS": _ladder(tier)})


def test_a_negative_override_tier_reads_as_the_first() -> None:
    override = PurchaseLimitOverride(tier=-1, per_purchase=None, window=None, expires_at=None)
    assert override.amounts(DEFAULT_PURCHASE_TIERS) == (Decimal("20"), Decimal("40"))


def test_the_window_must_cover_the_settling_period_and_the_first_tier_the_minimum() -> None:
    with pytest.raises(ValueError, match="NORTHROUTER_PURCHASE_WINDOW_DAYS must not be shorter"):
        load_settings({**PURCHASES, "NORTHROUTER_PURCHASE_SETTLE_DAYS": "14", "NORTHROUTER_PURCHASE_WINDOW_DAYS": "7"})
    with pytest.raises(ValueError, match="NORTHROUTER_PURCHASE_SETTLE_DAYS"):
        load_settings({**PURCHASES, "NORTHROUTER_PURCHASE_SETTLE_DAYS": "0"})
    first_below_minimum = '[{"settled": "0", "per_purchase": "4", "window": "40"}]'
    with pytest.raises(ValueError, match="first tier's per_purchase"):
        load_settings({**PURCHASES, "NORTHROUTER_PURCHASE_TIERS": first_below_minimum})
    # Without purchases the ladder's bounds do not matter, as with the purchase range.
    assert load_settings(
        {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN, "NORTHROUTER_PURCHASE_TIERS": first_below_minimum}
    ).purchase_tiers[0].per_purchase == Decimal("4")


def test_the_automatic_tier_is_the_highest_the_settled_credits_reach_unless_held() -> None:
    tiers = DEFAULT_PURCHASE_TIERS
    assert [
        automatic_tier(tiers, Decimal(value), held=False) for value in ("0", "19.99", "20", "119", "120", "600")
    ] == [
        0,
        0,
        1,
        1,
        2,
        3,
    ]
    assert automatic_tier(tiers, Decimal("10000"), held=True) == 0


# The window


async def _colleague(db: AsyncSession, org_id: uuid.UUID) -> TenancyUser:
    """Another admin of the organization, with a verified email address."""
    _org_id, user, _workspace, _key = await seed_tenancy_org(db, org_id=org_id, role="admin")
    user.email_verified_at = datetime.now(UTC)
    await db.commit()
    return user


def _expires(fake: FakeStripe) -> list[str]:
    """The sessions the overlay asked Stripe to expire."""
    return [request.url.path.split("/")[-2] for request in fake.posts_ending("/expire")]


@pytest.mark.asyncio
async def test_a_new_organization_can_buy_its_first_tier_and_others_open_checkouts_count(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    admin = await _colleague(db, org_id)
    await _payment(db, org_id, "15", days_ago=1)
    async with await _signed_in(db, owner, fake) as client, await _signed_in(db, admin, fake) as other:
        config = await _config(client)
        assert config["can_purchase"] is True and config["max_purchase"] == "20.000000"
        limit = config["purchase_limit"]
        assert limit["window_days"] == 30
        assert (limit["per_purchase_max"], limit["window_max"], limit["window_used"]) == ("20.00", "40.00", "15.00")
        assert limit["room_frees_at"] is None
        assert "tier" not in json.dumps(limit), "customers see their limit, never the tier"

        above = await _try_buy(client, "25")
        assert above.status_code == 422
        assert above.json()["detail"] == "This amount is above your organization's current purchase limit."
        assert not fake.posts("/v1/checkout/sessions"), "a refused purchase never reaches Stripe"

        # A colleague's open checkout counts against everyone else, and is never expired for them.
        theirs = await _buy(other, "20")
        config = await _config(client)
        assert (config["max_purchase"], config["purchase_limit"]["window_used"]) == ("5.000000", "35.00")
        refused = await _try_buy(client, "10")
        assert refused.status_code == 422
        assert refused.json()["detail"] == "Your organization can add up to $5 of credits for now."
        mine = (await _buy(client, "5"))["id"]
        fake.pay(mine)
        assert (await client.get(f"{BASE}/me/checkout-sessions/{mine}")).json()["status"] == "paid"

        config = await _config(client)
        assert config["can_purchase"] is False and config["purchase_blocked_reason"] == "limit_reached"
        assert config["purchase_limit"]["window_remaining"] == "0.00"
        reached = await _try_buy(client, "5")
        assert reached.status_code == 422
        assert reached.json()["detail"].startswith("Your organization has reached its purchase limit for now.")
        # More can be bought once the colleague's open checkout expires.
        frees = config["purchase_limit"]["room_frees_at"]
        assert datetime.fromisoformat(frees) == datetime.fromisoformat(theirs["expires_at"])
        # The colleague's own checkout is left out of what they see: starting again would replace it.
        assert (await _config(other))["max_purchase"] == "20.000000"
    assert len(fake.posts("/v1/checkout/sessions")) == 2
    assert _expires(fake) == []


@pytest.mark.asyncio
async def test_a_person_s_own_abandoned_checkouts_are_expired_to_make_room(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        first = (await _buy(client, "20"))["id"]
        second = (await _buy(client, "20"))["id"]
        assert _expires(fake) == [], "the second fitted beside the first, so nothing was expired"
        # Both were left unpaid. The operator sees the window full; the person who left them does not.
        assert (await client.get(url, headers=SERVICE)).json()["window_used"] == "40.00"
        config = await _config(client)
        assert (config["can_purchase"], config["max_purchase"], config["purchase_limit"]["window_used"]) == (
            True,
            "20.000000",
            "0.00",
        )

        third = (await _buy(client, "20"))["id"]
        assert sorted(_expires(fake)) == sorted([first, second])
        assert fake.sessions[first]["status"] == fake.sessions[second]["status"] == "expired"
        status = (await client.get(url, headers=SERVICE)).json()
        assert status["window_used"] == "20.00", "only the new checkout counts"
        old = await db.get(NrStripeCheckout, first, populate_existing=True)
        assert old is not None and old.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
        retried = await _try_buy(client, "20", key=old.client_key)
        assert retried.status_code == 409, "the expired checkout cannot be reopened"
    assert fake.sessions[third]["status"] == "open"


@pytest.mark.asyncio
async def test_checkouts_stripe_expired_stay_expired_when_the_new_checkout_fails(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        first_key = uuid.uuid4().hex
        first = (await _buy(client, "20", key=first_key))["id"]
        second = (await _buy(client, "20"))["id"]
        fake.fail_session_creates = 1
        failed = await _try_buy(client, "20")
        assert failed.status_code == 502
        assert sorted(_expires(fake)) == sorted([first, second])
        # The request rolled back, but Stripe expired both: they no longer count for anyone.
        assert (await client.get(url, headers=SERVICE)).json()["window_used"] == "0.00"
        retried = await _try_buy(client, "20", key=first_key)
        assert retried.status_code == 409, "the expired page is not handed out again"


@pytest.mark.asyncio
async def test_a_checkout_stripe_will_not_expire_keeps_counting(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        first = (await _buy(client, "20"))["id"]
        second = (await _buy(client, "20"))["id"]
        # Both are paid on Stripe, and the payments have not reached the overlay yet.
        fake.pay(first)
        fake.pay(second)
        refused = await _try_buy(client, "20")
    assert refused.status_code == 422
    assert refused.json()["detail"].startswith("Your organization has reached its purchase limit for now.")
    assert sorted(_expires(fake)) == sorted([first, second])
    assert len(fake.posts("/v1/checkout/sessions")) == 2, "no third checkout was made"


@pytest.mark.asyncio
async def test_an_expired_checkout_frees_its_room_and_a_paid_one_keeps_it(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        abandoned = (await _buy(client, "20"))["id"]
        paid = (await _buy(client, "20"))["id"]
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert status["window_used"] == "40.00"

        checkout = await db.get(NrStripeCheckout, abandoned, populate_existing=True)
        assert checkout is not None
        checkout.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        fake.pay(paid)
        assert (await client.get(f"{BASE}/me/checkout-sessions/{paid}")).json()["status"] == "paid"

        config = await _config(client)
        assert config["purchase_limit"]["window_used"] == "20.00", "the paid purchase counts, the expired one not"
        assert config["max_purchase"] == "20.000000"


@pytest.mark.asyncio
async def test_a_retry_of_a_checkout_already_started_is_not_refused_by_its_own_count(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        first = await _buy(client, "20", key="retry-key-0001")
        await _buy(client, "20")
        again = await _buy(client, "20", key="retry-key-0001")
    assert again["id"] == first["id"]


@pytest.mark.asyncio
async def test_a_refund_does_not_free_room_in_the_window(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "40", days_ago=2, reversed_credits="40")
    async with await _signed_in(db, owner, fake) as client:
        config = await _config(client)
    assert config["purchase_blocked_reason"] == "limit_reached"
    assert config["purchase_limit"]["window_used"] == "40.00"


@pytest.mark.asyncio
async def test_a_purchase_leaves_the_window_after_its_days(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "10", days_ago=31)
    await _payment(db, org_id, "30", days_ago=29.5)
    async with await _signed_in(db, owner, fake) as client:
        limit = (await _config(client))["purchase_limit"]
    # Both have settled (tier 1: 200 in the window), but only the newer one is still in the window.
    assert limit["window_used"] == "30.00" and limit["window_remaining"] == "170.00"
    assert limit["room_frees_at"] is None, "it can buy now, so there is no date to wait for"


def _days_until(value: str) -> float:
    return (datetime.fromisoformat(value) - datetime.now(UTC)) / timedelta(days=1)


@pytest.mark.asyncio
async def test_the_date_more_can_be_bought_counts_purchases_settling(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "20", days_ago=1)
    await _payment(db, org_id, "20", days_ago=1)
    async with await _signed_in(db, owner, fake) as client:
        config = await _config(client)
        assert config["purchase_blocked_reason"] == "limit_reached"
        # The window frees up in 29 days, but the purchases settle in 13 and reach tier 1 (200 per 30 days).
        assert 12.9 < _days_until(config["purchase_limit"]["room_frees_at"]) < 13.1
        refused = await _try_buy(client, "5")
    frees = datetime.fromisoformat(config["purchase_limit"]["room_frees_at"])
    assert refused.json()["detail"].endswith(f"You can add more credits starting {frees:%b} {frees.day}, {frees.year}.")


@pytest.mark.asyncio
async def test_the_date_more_can_be_bought_is_when_the_window_is_back_under_its_limit(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    # Bought before the limits existed: 110 in the window, far over tier 0's 40.
    await _payment(db, org_id, "10", days_ago=29)
    await _payment(db, org_id, "100", days_ago=5)
    async with await _signed_in(db, owner, fake) as client:
        limit = (await _config(client))["purchase_limit"]
    # The 10 leaves the window tomorrow, but 100 is still over 40. In 9 days the 100 settles, which
    # reaches tier 1 (110 settled), and 200 per 30 days leaves room for 80 more.
    assert 8.9 < _days_until(limit["room_frees_at"]) < 9.1


@pytest.mark.asyncio
async def test_the_date_more_can_be_bought_while_held_by_a_fraud_warning(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "20", days_ago=1, warned=True)
    await _payment(db, org_id, "20", days_ago=2)
    async with await _signed_in(db, owner, fake) as client:
        limit = (await _config(client))["purchase_limit"]
    # Held at tier 0, so settling raises nothing: more can be bought when the older purchase leaves the window.
    assert 27.9 < _days_until(limit["room_frees_at"]) < 28.1


# Promotion


@pytest.mark.asyncio
async def test_settled_purchases_raise_the_tier_and_recent_ones_do_not(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    # 120 bought yesterday: in the window, not settled, so tier 0 and already over its window.
    await _payment(db, org_id, "120", days_ago=1)
    async with await _signed_in(db, owner, fake) as client:
        config = await _config(client)
        assert config["purchase_blocked_reason"] == "limit_reached"
        assert config["purchase_limit"]["per_purchase_max"] == "20.00"

        # 20 bought 15 days ago has settled: tier 1 (80 per purchase, 200 in the window).
        await _payment(db, org_id, "20", days_ago=15)
        config = await _config(client)
        limit = config["purchase_limit"]
        assert (limit["per_purchase_max"], limit["window_max"], limit["window_used"]) == ("80.00", "200.00", "140.00")
        assert config["max_purchase"] == "60.000000"
        assert (await _try_buy(client, "60")).status_code == 200


@pytest.mark.asyncio
async def test_refunds_count_against_settled_purchases(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "20", days_ago=40, reversed_credits="5")
    async with await _signed_in(db, owner, fake) as client:
        limit = (await _config(client))["purchase_limit"]
        assert limit["per_purchase_max"] == "20.00", "15 settled is below tier 1"
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
    assert (status["automatic_tier"], status["settled_credits"]) == (0, "15.00")


@pytest.mark.asyncio
async def test_the_status_lists_the_configured_ladder_for_operator_surfaces(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    """The read view carries the tier ladder so an operator UI can offer valid tiers.

    ``limits_on`` clears ``NORTHROUTER_PURCHASE_TIERS``, so the ladder is exactly
    ``DEFAULT_PURCHASE_TIERS`` — compare the whole field, not a contract sketch.
    The customer view must stay ladder-free (README: tiers are never returned
    to customers).
    """
    org_id, owner = await _owner(db)
    async with await _signed_in(db, owner, fake) as client:
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        customer = (await _config(client))["purchase_limit"]
    assert status["tiers"] == [
        {
            "tier": index,
            "settled": f"{tier.settled:.2f}",
            "per_purchase": f"{tier.per_purchase:.2f}",
            "window": f"{tier.window:.2f}",
        }
        for index, tier in enumerate(DEFAULT_PURCHASE_TIERS)
    ]
    assert "tiers" not in customer and "settled" not in customer


@pytest.mark.asyncio
async def test_a_disputed_purchase_never_counts_and_an_open_dispute_holds_the_first_tier(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "200", days_ago=60)
    # A dispute that was won: the payment is no longer disputed, but it never counts.
    await _payment(db, org_id, "500", days_ago=60, dispute_opened=True)
    async with await _signed_in(db, owner, fake) as client:
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert (status["automatic_tier"], status["settled_credits"], status["held_by_dispute"]) == (2, "200.00", False)

        # A dispute still open (or lost) holds the organization on the first tier.
        await _payment(db, org_id, "20", days_ago=50, disputed=True)
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert (status["automatic_tier"], status["held_by_dispute"]) == (0, True)
        assert (await _config(client))["purchase_limit"]["per_purchase_max"] == "20.00"


@pytest.mark.asyncio
async def test_a_purchase_with_an_early_fraud_warning_never_counts_and_holds_the_first_tier(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "200", days_ago=60)
    async with await _signed_in(db, owner, fake) as client:
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert (status["automatic_tier"], status["held_by_fraud_warning"]) == (2, False)

        # Settled long ago and never disputed, but Radar warned about it: it does not count,
        # and the organization is held on the first tier.
        await _payment(db, org_id, "500", days_ago=60, warned=True)
        status = (await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)).json()
        assert (status["automatic_tier"], status["settled_credits"]) == (0, "200.00")
        assert (status["held_by_fraud_warning"], status["held_by_dispute"]) == (True, False)
        assert (await _config(client))["purchase_limit"]["per_purchase_max"] == "20.00"


@pytest.mark.asyncio
async def test_a_dispute_marks_its_payment_for_good_even_once_won(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, _owner_user, client, session_id = await _paid_purchase(db, fake, amount="20")
    dispute = fake.dispute(session_id)
    async with aclosing(client):
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", dispute, created=int(time.time()) - 60))
        payment = await db.get(NrStripePayment, session_id, populate_existing=True)
        assert payment is not None and payment.disputed and payment.dispute_opened_at is not None
        opened = payment.dispute_opened_at
        await _deliver(client, fake.event("charge.dispute.funds_reinstated", dispute))
    payment = await db.get(NrStripePayment, session_id, populate_existing=True)
    assert payment is not None and not payment.disputed
    assert payment.dispute_opened_at == opened


# Operator overrides


@pytest.mark.asyncio
async def test_an_operator_can_raise_lower_and_remove_an_override(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "600", days_ago=40)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        # A dashboard session cannot change its own organization's limits, or read them this way.
        assert (await client.put(url, json={"tier": 3, "reason": "me"})).status_code in (401, 403)
        assert (await client.get(url)).status_code in (401, 403)

        status = (await client.get(url, headers=SERVICE)).json()
        assert (status["automatic_tier"], status["source"], status["override"]) == (3, "automatic", None)
        # Tier 3 allows 800 per purchase; the deployment ceiling of 500 still applies.
        assert (status["per_purchase_max"], status["window_max"]) == ("500.00", "4000.00")

        pinned = await client.put(
            url, json={"tier": 0, "reason": "Card shared with a disputed account"}, headers=SERVICE
        )
        assert pinned.status_code == 200, pinned.text
        body = pinned.json()
        assert (body["automatic_tier"], body["source"]) == (3, "override")
        set_at = datetime.fromisoformat(body["override"].pop("set_at"))
        assert abs(set_at - datetime.now(UTC)) < timedelta(minutes=1)
        assert body["override"] == {
            "tier": 0,
            "per_purchase_max": None,
            "window_max": None,
            "expires_at": None,
            "active": True,
            "superseded": False,
        }
        assert (body["per_purchase_max"], body["window_max"]) == ("20.00", "40.00")
        assert (await _config(client))["max_purchase"] == "20.000000"

        raised = await client.put(
            url,
            json={"per_purchase_max": "300", "window_max": "10000", "reason": "Known customer, signed contract"},
            headers=SERVICE,
        )
        assert raised.status_code == 200, raised.text
        assert (raised.json()["per_purchase_max"], raised.json()["window_max"]) == ("300.00", "10000.00")
        assert (await _try_buy(client, "300")).status_code == 200

        removed = await client.request("DELETE", url, json={"reason": "Back to automatic"}, headers=SERVICE)
        assert removed.status_code == 200, removed.text
        body = removed.json()
        assert (body["source"], body["override"], body["per_purchase_max"]) == ("automatic", None, "500.00")
        assert [(event["action"], event["tier"], event["per_purchase_max"]) for event in body["history"]] == [
            ("removed", None, None),
            ("set", None, "300.00"),
            ("set", 0, None),
        ]
        assert {event["principal"] for event in body["history"]} == {"service"}
        assert body["history"][2]["reason"] == "Card shared with a disputed account"

        # Removing again changes nothing and records nothing.
        again = await client.request("DELETE", url, json={"reason": "again"}, headers=SERVICE)
        assert len(again.json()["history"]) == 3


async def _backdate_overrides(db: AsyncSession, org_id: uuid.UUID, by: timedelta) -> None:
    """Move the organization's override changes into the past, so a flag recorded now comes after them."""
    org = await _org_row(db, org_id)
    for event in (await db.scalars(select(NrPurchaseLimitEvent).where(NrPurchaseLimitEvent.org_id == org.id))).all():
        event.created_at = event.created_at - by
    await db.commit()


@pytest.mark.asyncio
async def test_an_override_set_before_a_dispute_no_longer_raises_the_limit(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        raised = {"per_purchase_max": "500", "window_max": "5000", "reason": "Known customer"}
        assert (await client.put(url, json=raised, headers=SERVICE)).status_code == 200
        await _backdate_overrides(db, org_id, timedelta(days=1))
        session_id = (await _buy(client, "500"))["id"]
        fake.pay(session_id)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
        await _deliver(client, fake.event("charge.dispute.funds_withdrawn", fake.dispute(session_id)))
        # The dispute is lost and an operator reactivates the organization.
        reactivated = await client.post(
            f"{BASE}/orgs/{org_id}/status",
            json={"status": "active", "reason": "Reviewed", "effective_at": datetime.now(UTC).isoformat()},
            headers=SERVICE,
        )
        assert reactivated.status_code == 200, reactivated.text

        status = (await client.get(url, headers=SERVICE)).json()
        assert (status["source"], status["held_by_dispute"]) == ("automatic", True)
        assert (status["override"]["active"], status["override"]["superseded"]) == (True, True)
        assert (status["per_purchase_max"], status["window_max"]) == ("20.00", "40.00")
        assert (await _try_buy(client, "500")).status_code == 422

        alerts = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
        [lines] = [json.loads(row.payload_json)["lines"] for row in alerts if ":withdrawn" in row.dedupe_key]
        assert "Purchase limit now: $20 per purchase and $40 per 30 days." in lines
        assert any("was set before this" in line for line in lines)

        # A new override, set after the dispute, replaces the limit again.
        assert (await client.put(url, json={**raised, "reason": "Reviewed"}, headers=SERVICE)).status_code == 200
        status = (await client.get(url, headers=SERVICE)).json()
        assert (status["source"], status["override"]["superseded"], status["per_purchase_max"]) == (
            "override",
            False,
            "500.00",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["dispute", "early_fraud_warning"])
async def test_an_override_set_while_the_webhook_was_on_its_way_no_longer_raises_the_limit(
    limits_on: None, db: AsyncSession, fake: FakeStripe, flag: str
) -> None:
    """Stripe flagged the purchase before the override was set, and the overlay heard of it after.

    The override is compared with when the overlay recorded the flag, not with Stripe's time for it.
    """
    org_id, owner = await _owner(db)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        raised = {"per_purchase_max": "500", "window_max": "5000", "reason": "Known customer"}
        session_id = (await _buy(client, "20"))["id"]
        fake.pay(session_id)
        await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
        an_hour_ago = int(time.time()) - 3600
        if flag == "dispute":
            dispute = fake.dispute(session_id)
            dispute["created"] = an_hour_ago
            dispute["balance_transactions"][0]["created"] = an_hour_ago
            event = fake.event("charge.dispute.funds_withdrawn", dispute, created=an_hour_ago)
        else:
            warning = fake.early_fraud_warning(session_id)
            warning["created"] = an_hour_ago
            event = fake.event("radar.early_fraud_warning.created", warning, created=an_hour_ago)
        # The operator raises the limit now, before the delayed webhook arrives.
        assert (await client.put(url, json=raised, headers=SERVICE)).status_code == 200
        assert (await _deliver(client, event)).status_code == 200

        payment = await db.get(NrStripePayment, session_id, populate_existing=True)
        assert payment is not None and payment.fraud_recorded_at is not None
        stripe_time = payment.dispute_opened_at if flag == "dispute" else payment.early_fraud_warning_at
        assert stripe_time is not None and stripe_time.replace(tzinfo=UTC) < datetime.now(UTC) - timedelta(minutes=30)
        status = (await client.get(url, headers=SERVICE)).json()
        assert (status["source"], status["override"]["superseded"]) == ("automatic", True)
        assert (status["per_purchase_max"], status["window_max"]) == ("20.00", "40.00")
        if flag == "early_fraud_warning":
            # A warning does not suspend the organization, so checkout stays open: the limit is what stops it.
            refused = await _try_buy(client, "500")
            assert refused.status_code == 422
            assert refused.json()["detail"] == "This amount is above your organization's current purchase limit."


@pytest.mark.asyncio
async def test_an_older_override_still_lowers_the_limit(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "600", days_ago=40)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        pinned = {"per_purchase_max": "10", "window_max": "100", "reason": "Watching this one"}
        assert (await client.put(url, json=pinned, headers=SERVICE)).status_code == 200
        await _backdate_overrides(db, org_id, timedelta(days=1))
        # A dispute opened after the override and was won: it holds nothing, but the override is older.
        await _payment(db, org_id, "10", days_ago=0.01, dispute_opened=True)
        status = (await client.get(url, headers=SERVICE)).json()
    assert (status["automatic_tier"], status["held_by_dispute"], status["override"]["superseded"]) == (3, False, True)
    assert (status["source"], status["per_purchase_max"], status["window_max"]) == ("automatic", "10.00", "100.00")


@pytest.mark.asyncio
async def test_the_limit_alert_says_when_an_older_override_lowers_the_tier(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, owner = await _owner(db)
    await _payment(db, org_id, "600", days_ago=40)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        pinned = {"per_purchase_max": "10", "window_max": "30", "reason": "Watching this one"}
        assert (await client.put(url, json=pinned, headers=SERVICE)).status_code == 200
        await _backdate_overrides(db, org_id, timedelta(days=1))
        # A dispute opened after the override and was won: the override is older, and still lowers.
        await _payment(db, org_id, "10", days_ago=0.01, dispute_opened=True)
        for _ in range(2):
            session_id = (await _buy(client, "10"))["id"]
            fake.pay(session_id)
            await _deliver(client, fake.event("checkout.session.completed", fake.sessions[session_id]))
    alerts = (await db.scalars(select(NrNotification).where(NrNotification.kind == "operator_alert"))).all()
    [lines] = [json.loads(row.payload_json)["lines"] for row in alerts if "limit-reached" in row.dedupe_key]
    assert (
        "Limit: tier 3, lowered by an operator's override set before a dispute or early fraud warning, "
        "$10 per purchase and $30 per 30 days"
    ) in lines


@pytest.mark.asyncio
async def test_an_override_stops_applying_when_it_expires(limits_on: None, db: AsyncSession, fake: FakeStripe) -> None:
    org_id, owner = await _owner(db)
    url = f"{BASE}/orgs/{org_id}/purchase-limits"
    async with await _signed_in(db, owner, fake) as client:
        until = (datetime.now(UTC) + timedelta(days=7)).isoformat()
        set_ = await client.put(url, json={"tier": 2, "expires_at": until, "reason": "Trial"}, headers=SERVICE)
        assert set_.status_code == 200, set_.text
        assert (await _config(client))["max_purchase"] == "200.000000"

        org = await _org_row(db, org_id)
        org.purchase_limit_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
        status = (await client.get(url, headers=SERVICE)).json()
        assert status["source"] == "automatic" and status["override"]["active"] is False
        assert (await _config(client))["max_purchase"] == "20.000000"
        assert (await _try_buy(client, "100")).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"reason": "neither"}, "Give either tier or both"),
        ({"tier": 1, "per_purchase_max": "50", "window_max": "100", "reason": "both"}, "not both"),
        ({"per_purchase_max": "50", "reason": "half"}, "Give either tier or both"),
        ({"tier": 4, "reason": "no such tier"}, "tier must be between 0 and 3"),
        ({"per_purchase_max": "501", "window_max": "1000", "reason": "above ceiling"}, "between 5.00 and 500.00"),
        ({"per_purchase_max": "4", "window_max": "1000", "reason": "below minimum"}, "between 5.00 and 500.00"),
        ({"per_purchase_max": "50", "window_max": "40", "reason": "window"}, "window_max must not be below"),
        ({"per_purchase_max": "50.50", "window_max": "100", "reason": "cents"}, "whole number of credits"),
        ({"tier": 1, "expires_at": "2020-01-01T00:00:00Z", "reason": "past"}, "expires_at must be in the future"),
        ({"tier": 1, "reason": "   "}, "reason must not be blank"),
    ],
)
async def test_an_override_that_makes_no_usable_limit_is_refused(
    limits_on: None, db: AsyncSession, fake: FakeStripe, body: dict[str, Any], detail: str
) -> None:
    org_id, _owner_user = await _owner(db)
    async with _client(db, fake) as client:
        response = await client.put(f"{BASE}/orgs/{org_id}/purchase-limits", json=body, headers=SERVICE)
    assert response.status_code == 422
    assert detail in response.text
    assert not (await db.scalars(select(NrPurchaseLimitEvent))).all()


@pytest.mark.asyncio
async def test_an_organization_not_allowed_to_buy_shows_no_limit(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    _org_id, owner = await _owner(db, purchases_allowed=False)
    async with await _signed_in(db, owner, fake) as client:
        config = await _config(client)
    assert config["purchase_blocked_reason"] == "not_allowed" and config["purchase_limit"] is None


@pytest.mark.asyncio
async def test_reading_the_limits_of_an_organization_never_billed_creates_nothing(
    limits_on: None, db: AsyncSession, fake: FakeStripe
) -> None:
    org_id, _user, _workspace, _key = await seed_tenancy_org(db)
    async with _client(db, fake) as client:
        read = await client.get(f"{BASE}/orgs/{org_id}/purchase-limits", headers=SERVICE)
        unknown = await client.get(f"{BASE}/orgs/{uuid.uuid4()}/purchase-limits", headers=SERVICE)
    assert read.status_code == 200, read.text
    body = read.json()
    # No billing row: refused at checkout (fail-closed), so the read says purchases are off.
    assert (body["purchases_allowed"], body["automatic_tier"], body["per_purchase_max"]) == (False, 0, "20.00")
    assert body["history"] == []
    assert await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == org_id)) is None
    assert unknown.status_code == 404


# Concurrency


async def _start(
    session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe, token: str, amount: str
) -> httpx.Response:
    async with session_factory() as db, _client(db, fake) as client:
        client.cookies.set(SESSION_COOKIE_NAME, token)
        return await _try_buy(client, amount)


@pytest.mark.asyncio
async def test_pg_checkouts_started_together_stay_within_the_window(
    limits_on: None, pg_session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe
) -> None:
    async with pg_session_factory() as setup:
        org_id, owner = await _owner(setup)
        await NorthRouterBillingAdapter(setup, current_settings()).ensure_org(org_id)
        await setup.commit()
        # Four people, so no one's checkout is expired to make room for their own next one.
        people = [owner, *[await _colleague(setup, org_id) for _ in range(3)]]
        tokens = [await _session_token(setup, person) for person in people]

    async def slow_stripe(_request: httpx.Request) -> None:
        # Every start reads the window before any of them has written its checkout.
        await asyncio.sleep(0.05)

    fake.before_request = slow_stripe
    results = await asyncio.gather(*(_start(pg_session_factory, fake, token, "15") for token in tokens))
    # 40 in the window fits two checkouts of 15; the other two are refused.
    assert sorted(response.status_code for response in results) == [200, 200, 422, 422]


@pytest.mark.asyncio
async def test_pg_a_purchase_credited_while_the_window_is_read_still_counts(
    limits_on: None, pg_session_factory: async_sessionmaker[AsyncSession], fake: FakeStripe
) -> None:
    async with pg_session_factory() as setup:
        org_id, owner = await _owner(setup)
        async with await _signed_in(setup, owner, fake) as client:
            paid = (await _buy(client, "20"))["id"]
            await _buy(client, "20")
        fake.pay(paid)

    async with pg_session_factory() as reader:
        org = await _org_row(reader, org_id)
        await reader.commit()
        execute = reader.execute
        credited = False

        async def credit_before_reading_checkouts(statement: Any, *args: Any, **kwargs: Any) -> Any:
            # Just before the open checkouts are read, another connection credits the paid one. Had the
            # payments been read already, the purchase would be in neither count.
            nonlocal credited
            if not credited and "nr_stripe_checkouts" in str(statement):
                credited = True
                async with pg_session_factory() as webhook:
                    session = fake._view_session(fake.sessions[paid], {"expand[0]": "payment_intent.latest_charge"})
                    assert (await fulfil_session(webhook, current_settings(), session)).status == "paid"
                    await webhook.commit()
            return await execute(statement, *args, **kwargs)

        reader.execute = credit_before_reading_checkouts  # type: ignore[method-assign]
        limit = await purchase_limit(reader, current_settings(), org, datetime.now(UTC))
    assert credited
    # 20 paid and 20 open: the paid one may be counted twice, but never left out.
    assert limit.window_used >= Decimal("40")
