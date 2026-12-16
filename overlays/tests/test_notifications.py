"""Billing mail: low-balance arming, who gets what, the sweep, rendering, and the caller's choices."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

import northrouter_billing.notification_routes as notification_routes
from conftest import SERVICE_TOKEN, configure_from_environment, seed_tenancy_org
from gateway.api.deps import get_config, get_db
from gateway.container import build_container
from gateway.core.config import GatewayConfig
from gateway.exceptions import TenancyError
from gateway.models.tenancy import DashboardSession, Organization
from gateway.models.tenancy import User as TenancyUser
from gateway.ports.billing_port import NO_TOOLS, BilledModel, ToolUse
from gateway.services.dashboard_session_service import SESSION_COOKIE_NAME, hash_session_token
from gateway.services.mail.mailer import Mailer
from gateway.services.mail.message import MailDelivery, MailMessage
from northrouter_billing import notifications
from northrouter_billing.adapter import NorthRouterBillingAdapter, post_ledger
from northrouter_billing.fx import record_rate
from northrouter_billing.models import NrNotification, NrNotificationOptOut, NrOrg
from northrouter_billing.notification_routes import notification_router
from northrouter_billing.settings import current_settings, load_settings

SERVICE = {"Authorization": f"Bearer {SERVICE_TOKEN}"}
TOKEN = {"NORTHROUTER_BILLING_SERVICE_TOKEN": SERVICE_TOKEN}
BASE = "/api/v1/nr/billing"


class FakeMailer:
    """The parts of core's Mailer the sweep uses, recording what it would have sent."""

    def __init__(self, *, ready: bool = True, refuse: set[str] | None = None) -> None:
        self.can_deliver_links = ready
        self.asset_root = "https://app.example.ca"
        self.refuse = refuse or set()
        self.sent: list[tuple[str, MailMessage]] = []
        # Every send the sweep attempted, refused ones included, so a retry can be compared with the
        # render it repeats.
        self.attempts: list[tuple[str, MailMessage]] = []

    def link(self, path: str) -> str:
        return f"https://app.example.ca{path}"

    async def send(self, *, to: str, message: MailMessage, **_kwargs: Any) -> MailDelivery:
        self.attempts.append((to, message))
        if to in self.refuse or "*" in self.refuse:
            return MailDelivery(delivered=False, transport="fake", reason="mailbox unavailable")
        self.sent.append((to, message))
        return MailDelivery(delivered=True, transport="fake")

    def to(self) -> list[str]:
        return sorted(address for address, _message in self.sent)


async def _sweep(db: AsyncSession, mailer: FakeMailer, now: datetime | None = None) -> dict[str, Any]:
    return await notifications.sweep(db, cast(Mailer, mailer), current_settings(), now=now)


def _utc(moment: datetime | None) -> datetime:
    # SQLite hands timestamps back without a time zone.
    assert moment is not None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


async def _rows(db: AsyncSession) -> list[NrNotification]:
    query = select(NrNotification).order_by(NrNotification.created_at)
    return list(await db.scalars(query.execution_options(populate_existing=True)))


async def _next_due(db: AsyncSession) -> datetime:
    """When the earliest pending row may be tried again."""
    return min(_utc(row.next_attempt_at) for row in await _rows(db) if row.state == "pending")


async def _org(
    db: AsyncSession, credits: str = "20", *, name: str | None = None
) -> tuple[uuid.UUID, NrOrg, TenancyUser]:
    org_id, owner, _workspace, _key = await seed_tenancy_org(db, role="owner")
    owner.email_verified_at = datetime.now(UTC)
    if name is not None:
        organization = await db.get(Organization, org_id)
        assert organization is not None
        organization.name = name
    org = await NorthRouterBillingAdapter(db).ensure_org(org_id)
    await post_ledger(db, org_id=org.id, entry_type="grant", amount=Decimal(credits), ref=f"seed:{uuid.uuid4()}")
    await db.commit()
    return org_id, org, owner


async def _member(db: AsyncSession, org_id: uuid.UUID, role: str, *, verified: bool = True) -> TenancyUser:
    _org_id, user, _workspace, _key = await seed_tenancy_org(db, org_id=org_id, role=role)
    if verified:
        user.email_verified_at = datetime.now(UTC)
    await db.commit()
    return user


async def _spend(db: AsyncSession, org_id: uuid.UUID, amount: str) -> None:
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id, amount=Decimal(amount), billed=None, tools=NO_TOOLS
    )
    await db.commit()


async def _top_up(db: AsyncSession, org: NrOrg, amount: str) -> None:
    await post_ledger(db, org_id=org.id, entry_type="grant", amount=Decimal(amount), ref=f"top-up:{uuid.uuid4()}")
    await db.commit()


async def _kinds(db: AsyncSession, org: NrOrg | None = None) -> list[str]:
    query = select(NrNotification.kind).order_by(NrNotification.created_at)
    if org is not None:
        query = query.where(NrNotification.org_id == org.id)
    return list(await db.scalars(query.execution_options(populate_existing=True)))


# Settings


def test_settings_read_the_threshold_default_and_operator_addresses() -> None:
    defaults = load_settings(TOKEN)
    assert (defaults.low_balance_default, defaults.operator_alert_emails) == (Decimal("5.000000"), ())
    configured = load_settings(
        {
            **TOKEN,
            "NORTHROUTER_LOW_BALANCE_DEFAULT": "12.50",
            "NORTHROUTER_OPERATOR_ALERT_EMAILS": " Ops@Example.ca, billing@example.ca ,ops@example.ca",
        }
    )
    assert configured.low_balance_default == Decimal("12.500000")
    assert configured.operator_alert_emails == ("ops@example.ca", "billing@example.ca")
    assert "ops@example.ca" not in repr(configured)
    with pytest.raises(ValueError, match="NORTHROUTER_LOW_BALANCE_DEFAULT"):
        load_settings({**TOKEN, "NORTHROUTER_LOW_BALANCE_DEFAULT": "-1"})
    with pytest.raises(ValueError, match="NORTHROUTER_OPERATOR_ALERT_EMAILS"):
        load_settings({**TOKEN, "NORTHROUTER_OPERATOR_ALERT_EMAILS": "ops@example.ca, not-an-address"})


# Arming


@pytest.mark.asyncio
async def test_each_crossing_of_the_threshold_and_the_floor_mails_once(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")  # 4: at or below the default 5
    await _spend(db, org_id, "1")  # 3: still low, already told
    assert await _kinds(db, org) == ["low_balance"]

    await _top_up(db, org, "10")  # 13: re-armed
    await _spend(db, org_id, "9")  # 4: low again
    await _spend(db, org_id, "3.5")  # 0.5: below the 1.00 floor
    await _spend(db, org_id, "0.25")
    assert await _kinds(db, org) == ["low_balance", "low_balance", "credits_exhausted"]
    row = await db.scalar(select(NrNotification).where(NrNotification.kind == "credits_exhausted"))
    assert row is not None
    assert json.loads(row.payload_json) == {"balance": "0.500000", "threshold": "5.000000", "floor": "1.000000"}


@pytest.mark.asyncio
async def test_one_charge_that_crosses_both_lines_sends_only_the_exhausted_mail(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "19.5")
    assert await _kinds(db, org) == ["credits_exhausted"]
    await _top_up(db, org, "2")  # 2.5: out of the hole, still under the threshold
    await _spend(db, org_id, "0.5")
    assert await _kinds(db, org) == ["credits_exhausted"], "low balance stays disarmed until the balance clears it"


@pytest.mark.asyncio
async def test_a_charge_in_two_currencies_that_crosses_both_lines_mails_only_that_credits_are_exhausted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_TOOL_PRICE_CURRENCY", "USD")
    configure_from_environment()
    await record_rate(
        db,
        from_currency="USD",
        base_rate=Decimal("1.3712"),
        reference_rate=None,
        reference_provider=None,
        source="stripe",
        source_ref="fxq_test",
        margin_percent=Decimal("0"),
        now=datetime.now(UTC),
    )
    org_id, org, owner = await _org(db, "2")
    billed = BilledModel(provider="vllm", model="llama", open_weights=True, instance="sovereign")
    # C$1.00 for the model takes the balance to 1.00, under the threshold; US$0.50 of search
    # (C$0.6856) takes it under the 1.00 floor. Each is its own ledger row.
    await NorthRouterBillingAdapter(db).charge(
        organization_id=org_id,
        amount=Decimal("1.50"),
        billed=billed,
        tools={"web_search": ToolUse(calls=2, amount=Decimal("0.50"))},
    )
    await db.commit()
    assert await _kinds(db, org) == ["low_balance", "credits_exhausted"]
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["sent"] == 1
    exhausted = await db.scalar(select(NrNotification).where(NrNotification.kind == "credits_exhausted"))
    assert exhausted is not None and exhausted.state == "sent"
    low = await db.scalar(select(NrNotification).where(NrNotification.kind == "low_balance"))
    assert low is not None and low.state == "skipped"
    assert low.last_error == "credits are exhausted, and the credits-exhausted mail covers it"
    assert owner.email in mailer.to()


@pytest.mark.asyncio
async def test_rising_or_a_grant_into_low_balance_never_mails(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "1")
    await _top_up(db, org, "2")  # 3: low, but it rose
    assert await _kinds(db, org) == []
    await _spend(db, org_id, "0.5")  # 2.5: falling and armed
    assert await _kinds(db, org) == ["low_balance"]


# Recipients and the sweep


@pytest.mark.asyncio
async def test_low_balance_mail_goes_to_owners_and_admins_who_want_it(db: AsyncSession) -> None:
    org_id, org, owner = await _org(db, "20", name="Acme <Research>")
    admin = await _member(db, org_id, "admin")
    opted_out = await _member(db, org_id, "admin")
    await _member(db, org_id, "member")
    await _member(db, org_id, "owner", verified=False)
    db.add(NrNotificationOptOut(user_id=opted_out.id, kind="low_balance", created_at=datetime.now(UTC)))
    await db.commit()
    await _spend(db, org_id, "16")

    mailer = FakeMailer()
    result = await _sweep(db, mailer)
    assert result == {"sent": 1, "skipped": 0, "failed": 0, "retrying": 0, "more": False}
    assert mailer.to() == sorted([str(owner.email), str(admin.email)])
    message = mailer.sent[0][1]
    assert message.subject == "Acme <Research> is low on credits"
    assert "$4.00" in message.text and "$5.00" in message.text and "C$" not in message.text
    assert "https://app.example.ca/account#notifications" in message.text
    assert "Acme &lt;Research&gt;" in message.html and "<Research>" not in message.html
    assert "{{" not in message.html and "{{" not in message.text
    row = await db.scalar(select(NrNotification))
    assert row is not None and (row.state, row.sent_at is not None) == ("sent", True)

    assert (await _sweep(db, mailer))["sent"] == 0, "a sent mail is never sent again"


@pytest.mark.asyncio
async def test_a_low_balance_mail_topped_up_before_the_sweep_is_skipped(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    await _top_up(db, org, "50")
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["skipped"] == 1
    row = await db.scalar(select(NrNotification))
    assert row is not None and row.state == "skipped" and "credits were added" in (row.last_error or "")
    assert not mailer.sent


@pytest.mark.asyncio
async def test_a_suspended_organization_is_not_told_to_add_credits(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    org.status = "suspended"
    await db.commit()
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["skipped"] == 1
    assert await db.scalar(select(NrNotification.last_error)) == "organization is suspended"
    assert not mailer.sent


@pytest.mark.asyncio
async def test_a_mail_skipped_while_suspended_is_sent_on_the_next_fall_after_reactivation(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")  # 4: low
    org.status = "suspended"
    await db.commit()
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["skipped"] == 1
    org.status = "active"
    await db.commit()
    await _spend(db, org_id, "0.5")  # 3.5: still low, and the suspension kept it from being told
    assert await _kinds(db, org) == ["low_balance", "low_balance"]
    assert (await _sweep(db, mailer))["sent"] == 1


@pytest.mark.asyncio
async def test_without_mail_configured_or_without_recipients_mail_is_skipped(db: AsyncSession) -> None:
    org_id, _org_row, owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    assert (await _sweep(db, FakeMailer(ready=False)))["skipped"] == 1

    other_id, _other, other_owner = await _org(db, "20")
    db.add(NrNotificationOptOut(user_id=other_owner.id, kind="low_balance", created_at=datetime.now(UTC)))
    await db.commit()
    await _spend(db, other_id, "16")
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["skipped"] == 1
    reasons = set(await db.scalars(select(NrNotification.last_error)))
    assert reasons == {
        "mail is not configured on this deployment",
        "no owner or admin with a verified address wants it",
    }
    assert owner.email not in mailer.to()


def test_the_retry_delay_doubles_from_a_minute_up_to_an_hour() -> None:
    delays = [notifications.retry_delay(attempts) for attempts in range(1, 9)]
    assert delays == [timedelta(minutes=minutes) for minutes in (1, 2, 4, 8, 16, 32, 60, 60)]
    assert notifications.retry_delay(10_000) == timedelta(hours=1)


@pytest.mark.asyncio
async def test_a_failed_send_waits_out_its_delay_before_it_is_tried_again(db: AsyncSession) -> None:
    org_id, _org_row, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    [row] = await _rows(db)
    start = _utc(row.created_at)
    failing = FakeMailer(refuse={"*"})

    result = await _sweep(db, failing, start)
    [row] = await _rows(db)
    assert (result["retrying"], result["more"], row.state, row.attempts) == (1, False, "pending", 1)
    assert _utc(row.next_attempt_at) == start + timedelta(minutes=1)
    assert row.last_error == "mailbox unavailable"

    # Before the delay is up, the sweep leaves it alone.
    result = await _sweep(db, failing, start + timedelta(seconds=30))
    [row] = await _rows(db)
    assert result == {"sent": 0, "skipped": 0, "failed": 0, "retrying": 0, "more": False}
    assert row.attempts == 1

    await _sweep(db, failing, start + timedelta(minutes=1))
    [row] = await _rows(db)
    assert row.attempts == 2
    assert _utc(row.next_attempt_at) == start + timedelta(minutes=3)


@pytest.mark.asyncio
async def test_a_mail_outage_shorter_than_72_hours_loses_no_customer_mail_or_operator_alert(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    org_id, _org_row, owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    await notifications.alert_operator(db, key="test:outage", title="A paid purchase was not credited", lines=[])
    await db.commit()
    start = min(_utc(row.created_at) for row in await _rows(db))
    outage_ends = start + timedelta(hours=71)

    failing = FakeMailer(refuse={"*"})
    now = start
    while now < outage_ends:
        result = await _sweep(db, failing, now)
        assert result["failed"] == 0
        now = await _next_due(db)
    assert {row.state for row in await _rows(db)} == {"pending"}

    working = FakeMailer()
    result = await _sweep(db, working, now)
    assert result["sent"] == 2
    assert working.to() == sorted([str(owner.email), "ops@example.ca"])
    # Once mail works again, pending mail goes out within the longest delay.
    assert now - outage_ends <= notifications.RETRY_MAX_DELAY
    assert {row.state for row in await _rows(db)} == {"sent"}


@pytest.mark.asyncio
async def test_a_mail_undelivered_for_72_hours_is_tried_at_the_deadline_then_given_up(db: AsyncSession) -> None:
    org_id, _org_row, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    [row] = await _rows(db)
    start = _utc(row.created_at)
    deadline = start + notifications.RETRY_WINDOW
    failing = FakeMailer(refuse={"*"})

    now = start
    tried_at: list[datetime] = []
    while True:
        result = await _sweep(db, failing, now)
        tried_at.append(now)
        [row] = await _rows(db)
        if row.state != "pending":
            break
        now = await _next_due(db)

    assert (result["failed"], row.state, row.last_error) == (1, "failed", "mailbox unavailable")
    assert tried_at[-1] == deadline and tried_at[-2] < deadline
    # 0, 1, 3, 7, 15, 31 and 63 minutes, then hourly until 71h03m, then at 72h.
    assert row.attempts == len(tried_at) == 78
    assert row.next_attempt_at is None
    assert (await _sweep(db, failing, deadline + timedelta(days=1)))["failed"] == 0


@pytest.mark.asyncio
async def test_a_balance_mail_is_skipped_if_the_organization_topped_up_while_mail_was_down(db: AsyncSession) -> None:
    org_id, org, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    [row] = await _rows(db)
    start = _utc(row.created_at)
    await _sweep(db, FakeMailer(refuse={"*"}), start)
    await _top_up(db, org, "50")

    working = FakeMailer()
    assert (await _sweep(db, working, await _next_due(db)))["skipped"] == 1
    [row] = await _rows(db)
    assert (row.state, row.last_error, working.sent) == ("skipped", "credits were added before it was sent", [])


@pytest.mark.asyncio
async def test_a_database_error_while_preparing_one_mail_is_retried_and_does_not_hold_up_the_rest(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken_id, broken_org, _broken_owner = await _org(db, "20")
    healthy_id, _healthy_org, healthy_owner = await _org(db, "20")
    await _spend(db, broken_id, "16")
    await _spend(db, healthy_id, "16")
    # The sweep's rollback expires every object in the session, the test's too.
    healthy_email, broken_org_id = str(healthy_owner.email), broken_org.id
    real_manager_addresses = notifications.manager_addresses

    async def failing_for_one_org(session: AsyncSession, otari_org_id: uuid.UUID, kind: str) -> list[str]:
        if otari_org_id == broken_id:
            # On PostgreSQL a failed statement aborts the transaction until it is rolled back.
            await session.execute(text("SELECT * FROM nr_no_such_table"))
        return await real_manager_addresses(session, otari_org_id, kind)

    monkeypatch.setattr(notifications, "manager_addresses", failing_for_one_org)
    now = datetime.now(UTC)
    mailer = FakeMailer()
    result = await _sweep(db, mailer, now)

    assert (result["retrying"], result["sent"]) == (1, 1)
    assert mailer.to() == [healthy_email]
    broken = await db.scalar(
        select(NrNotification).where(NrNotification.org_id == broken_org_id).execution_options(populate_existing=True)
    )
    assert broken is not None and (broken.state, broken.attempts) == ("pending", 1)
    assert _utc(broken.next_attempt_at) == now + notifications.RETRY_FIRST_DELAY
    assert broken.last_error is not None and "nr_no_such_table" in broken.last_error

    monkeypatch.setattr(notifications, "manager_addresses", real_manager_addresses)
    assert (await _sweep(db, mailer, now + notifications.RETRY_FIRST_DELAY))["sent"] == 1


@pytest.mark.asyncio
async def test_a_mail_that_reached_one_recipient_is_not_resent(db: AsyncSession) -> None:
    org_id, _org_row, owner = await _org(db, "20")
    admin = await _member(db, org_id, "admin")
    await _spend(db, org_id, "16")
    partial = FakeMailer(refuse={str(admin.email)})
    assert (await _sweep(db, partial))["sent"] == 1
    assert partial.to() == [str(owner.email)]
    [row] = await _rows(db)
    assert (row.state, row.last_error) == ("sent", "1 of 2 not delivered: mailbox unavailable")
    assert (await _sweep(db, FakeMailer(), datetime.now(UTC) + timedelta(hours=2)))["sent"] == 0


@pytest.mark.asyncio
async def test_operator_alerts_go_to_the_configured_addresses_once(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    lines = ["Checkout Session: cs_test_1", "Why: <credits> do not match"]
    assert await notifications.alert_operator(db, key="test:1", title="A paid purchase was not credited", lines=lines)
    assert not await notifications.alert_operator(db, key="test:1", title="again", lines=[])
    await db.commit()
    mailer = FakeMailer()
    await _sweep(db, mailer)
    [(to, message)] = mailer.sent
    assert to == "ops@example.ca"
    assert message.subject == "[North Router billing] A paid purchase was not credited"
    assert "Why: <credits> do not match" in message.text and "&lt;credits&gt;" in message.html


@pytest.mark.asyncio
async def test_operator_alerts_without_addresses_are_kept_and_skipped(db: AsyncSession) -> None:
    await notifications.alert_operator(db, key="test:2", title="Something", lines=["detail"])
    await db.commit()
    assert (await _sweep(db, FakeMailer()))["skipped"] == 1
    row = await db.scalar(select(NrNotification))
    assert row is not None and row.last_error == "NORTHROUTER_OPERATOR_ALERT_EMAILS is not set"


@pytest.mark.asyncio
async def test_an_operator_alert_mail_carries_the_event_a_consumer_parses(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    lines = ["Checkout Session: cs_test_1", "Why: <credits> do not match"]
    assert await notifications.alert_operator(
        db, key="test:event", title="A paid purchase was not credited", lines=lines
    )
    await db.commit()
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["sent"] == 1
    [(to, message)] = mailer.sent
    assert to == "ops@example.ca"
    event = message.event
    assert event is not None
    assert event["schema"] == "otari.operator_event.v1"
    row = await db.scalar(select(NrNotification))
    assert row is not None
    # The row's own id: stable across retries, and distinct per deployment even when two
    # deployments enqueue the same dedupe key on the same day.
    assert event["event_id"] == str(row.id)
    assert event["type"] == "billing_operator_alert"
    assert event["severity"] == "warning"
    assert event["occurred_at"] == _utc(row.created_at).isoformat()
    assert event["deployment"] == "app.example.ca"  # The mailer's asset_root host.
    assert event["data"] == {"key": "test:event", "title": "A paid purchase was not credited", "lines": lines}


@pytest.mark.asyncio
async def test_the_operator_event_and_the_mail_text_cannot_drift_apart(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    lines = ["Checkout Session: cs_test_1", "Why: <credits> do not match"]
    await notifications.alert_operator(db, key="test:parity", title="A paid purchase was not credited", lines=lines)
    await db.commit()
    mailer = FakeMailer()
    await _sweep(db, mailer)
    [(_to, message)] = mailer.sent
    event = message.event
    assert event is not None
    data = event["data"]
    assert data["title"] in message.text
    for line in data["lines"]:
        assert line in message.text


@pytest.mark.asyncio
async def test_an_operator_alert_retried_by_the_sweep_repeats_its_event(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The consumer's dedupe contract: one alert delivered twice is still one event.

    The sweep re-renders a failed row and tries it again, so the re-sent message
    must carry the same event_id and occurred_at as the first attempt.
    """
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    await notifications.alert_operator(db, key="test:retry", title="A purchase was not credited", lines=["a"])
    await db.commit()
    [row] = await _rows(db)
    start = _utc(row.created_at)

    failing = FakeMailer(refuse={"*"})
    assert (await _sweep(db, failing, start))["retrying"] == 1
    working = FakeMailer()
    assert (await _sweep(db, working, start + timedelta(minutes=1)))["sent"] == 1

    first = failing.attempts[0][1].event
    again = working.sent[0][1].event
    assert first is not None and again is not None
    assert again["event_id"] == first["event_id"]
    assert again["occurred_at"] == first["occurred_at"]


@pytest.mark.asyncio
async def test_two_operator_alerts_get_two_event_ids(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NORTHROUTER_OPERATOR_ALERT_EMAILS", "ops@example.ca")
    configure_from_environment()
    await notifications.alert_operator(db, key="test:first", title="First", lines=[])
    await notifications.alert_operator(db, key="test:second", title="Second", lines=[])
    await db.commit()
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["sent"] == 2
    event_ids = []
    for _to, message in mailer.sent:
        assert message.event is not None
        event_ids.append(message.event["event_id"])
    assert len(set(event_ids)) == 2


@pytest.mark.asyncio
async def test_customer_mail_carries_no_event(db: AsyncSession) -> None:
    org_id, _org_row, _owner = await _org(db, "20")
    await _spend(db, org_id, "16")  # 4: at or below the default 5
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["sent"] == 1
    [(_to, message)] = mailer.sent
    assert message.subject.endswith("is low on credits")
    assert message.event is None


def test_every_overlay_mail_renders_against_the_current_layout() -> None:
    mailer = cast(Mailer, FakeMailer())
    settings = current_settings()
    payloads = {
        "credits_added": {"credits": "50", "balance": "62.4"},
        "low_balance": {"balance": "4", "threshold": "5"},
        "credits_exhausted": {"balance": "0.25", "floor": "1"},
    }
    for kind, payload in payloads.items():
        message = notifications.customer_message(kind, "Acme", payload, mailer, settings)
        assert "{{" not in message.html and "{{" not in message.text, kind
        assert "North Router" in message.text and "Acme" in message.subject
    added = notifications.customer_message("credits_added", "Acme", payloads["credits_added"], mailer, settings)
    assert added.subject == "$50.00 of credits added to Acme" and "$62.40" in added.text
    alert = notifications.operator_message({"title": "T", "lines": ["a", "b"]}, mailer)
    assert "{{" not in alert.html and "a\nb" in alert.text


def test_an_organization_name_or_alert_title_that_looks_like_a_placeholder_is_shown_as_written() -> None:
    mailer = cast(Mailer, FakeMailer())
    settings = current_settings()
    name = "Acme {{X}} {{HEADLINE}}"
    payloads = {
        "credits_added": {"credits": "50", "balance": "62.4"},
        "low_balance": {"balance": "4", "threshold": "5"},
        "credits_exhausted": {"balance": "0.25", "floor": "1"},
    }
    for kind, payload in payloads.items():
        message = notifications.customer_message(kind, name, payload, mailer, settings)
        assert name in message.subject and name in message.text and name in message.html, kind
    low = notifications.customer_message("low_balance", name, payloads["low_balance"], mailer, settings)
    assert low.subject == "Acme {{X}} {{HEADLINE}} is low on credits"

    title = "Drift on {{X}} {{DETAILS}}"
    alert = notifications.operator_message({"title": title, "lines": ["a"]}, mailer)
    assert alert.subject == f"[North Router billing] {title}"
    assert title in alert.text and title in alert.html


@pytest.mark.asyncio
async def test_mail_for_an_organization_whose_name_looks_like_a_placeholder_is_sent(db: AsyncSession) -> None:
    org_id, _org_row, owner = await _org(db, "20", name="Acme {{X}}")
    await _spend(db, org_id, "16")
    mailer = FakeMailer()
    assert (await _sweep(db, mailer))["sent"] == 1
    [(to, message)] = mailer.sent
    assert (to, message.subject) == (str(owner.email), "Acme {{X}} is low on credits")


# The caller's choices


def _app(db: AsyncSession, mailer: FakeMailer) -> FastAPI:
    app = FastAPI()
    app.state.container = build_container("northrouter_billing.overlay:register")
    app.include_router(notification_router, prefix="/api/v1")

    @app.exception_handler(TenancyError)
    async def _handle_tenancy_error(_request: Any, exc: TenancyError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    async def _override_db() -> Any:
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_config] = lambda: GatewayConfig(master_key="master-secret-token")
    return app


@pytest.fixture
def mailer(monkeypatch: pytest.MonkeyPatch) -> FakeMailer:
    fake = FakeMailer()
    monkeypatch.setattr(notification_routes, "Mailer", lambda _config: fake)
    return fake


async def _signed_in(db: AsyncSession, user: TenancyUser, mailer: FakeMailer) -> httpx.AsyncClient:
    token = f"session-{uuid.uuid4().hex}"
    db.add(
        DashboardSession(
            user_id=user.id, token_hash=hash_session_token(token), expires_at=datetime.now(UTC) + timedelta(hours=1)
        )
    )
    await db.commit()
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(db, mailer)), base_url="http://test")
    client.cookies.set(SESSION_COOKIE_NAME, token)
    return client


@pytest.mark.asyncio
async def test_a_manager_reads_and_changes_their_mail_and_the_threshold(db: AsyncSession, mailer: FakeMailer) -> None:
    org_id, org, owner = await _org(db, "20", name="Acme")
    async with await _signed_in(db, owner, mailer) as client:
        before = (await client.get(f"{BASE}/me/notifications")).json()
        assert before == {
            "organization_id": str(org_id),
            "organization_name": "Acme",
            "receives_billing_email": True,
            "role": "owner",
            "email_verified": True,
            "mail_enabled": True,
            "email": {"credits_added": True, "low_balance": True, "credits_exhausted": True},
            "low_balance_threshold": "5.000000",
            "low_balance_threshold_default": "5.000000",
            "low_balance_threshold_is_default": True,
            "can_edit_threshold": True,
            "min_available": "1.000000",
        }
        changed = await client.put(
            f"{BASE}/me/notifications",
            json={"email": {"credits_added": False}, "low_balance_threshold": "25.00"},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["email"] == {"credits_added": False, "low_balance": True, "credits_exhausted": True}
        assert (changed.json()["low_balance_threshold"], changed.json()["low_balance_threshold_is_default"]) == (
            "25.000000",
            False,
        )
        again = await client.put(f"{BASE}/me/notifications", json={"email": {"credits_added": True}})
        assert again.json()["email"]["credits_added"] is True and again.json()["low_balance_threshold"] == "25.000000"
        reset = await client.put(f"{BASE}/me/notifications", json={"low_balance_threshold": None})
        assert reset.json()["low_balance_threshold_is_default"] is True
        for bad in ({"low_balance_threshold": "-1"}, {"low_balance_threshold": "1.001"}, {"email": {"spam": True}}):
            assert (await client.put(f"{BASE}/me/notifications", json=bad)).status_code == 422


@pytest.mark.asyncio
async def test_raising_the_threshold_above_the_balance_waits_for_the_next_charge(
    db: AsyncSession, mailer: FakeMailer
) -> None:
    org_id, org, owner = await _org(db, "20")
    async with await _signed_in(db, owner, mailer) as client:
        await client.put(f"{BASE}/me/notifications", json={"low_balance_threshold": "50"})
    assert await _kinds(db, org) == []
    await _spend(db, org_id, "1")
    assert await _kinds(db, org) == ["low_balance"]


@pytest.mark.asyncio
async def test_a_member_chooses_their_own_mail_but_not_the_threshold(db: AsyncSession, mailer: FakeMailer) -> None:
    org_id, _org_row, _owner = await _org(db, "20")
    member = await _member(db, org_id, "member")
    async with await _signed_in(db, member, mailer) as client:
        view = (await client.get(f"{BASE}/me/notifications")).json()
        assert (view["receives_billing_email"], view["can_edit_threshold"]) == (False, False)
        refused = await client.put(f"{BASE}/me/notifications", json={"low_balance_threshold": "10"})
        assert refused.status_code == 403
        allowed = await client.put(f"{BASE}/me/notifications", json={"email": {"low_balance": False}})
        assert allowed.status_code == 200 and allowed.json()["email"]["low_balance"] is False


@pytest.mark.asyncio
async def test_the_sweep_route_needs_the_service_token(db: AsyncSession, mailer: FakeMailer) -> None:
    org_id, _org_row, owner = await _org(db, "20")
    await _spend(db, org_id, "16")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_app(db, mailer)), base_url="http://test") as client:
        assert (await client.post(f"{BASE}/notifications/sweep")).status_code == 401
        swept = await client.post(f"{BASE}/notifications/sweep", headers=SERVICE)
    assert swept.status_code == 200 and swept.json()["sent"] == 1
    assert mailer.to() == [str(owner.email)]
