"""Billing mail: the outbox rows causes write, who each goes to, and the sweep that sends them.

A cause (a charge crossing the low-balance threshold, a purchase credited, a
payment the overlay would not credit) writes one ``nr_notifications`` row in its
own transaction, keyed so it lands once however often the cause runs. Nothing on
the request path talks to a mail server. ``POST /notifications/sweep``, run from
cron every minute, sends what is pending.

Customer mail goes to the organization's owners and admins with a verified
address, less anyone who opted out of that kind; who they are is read when the
mail is sent. Operator mail goes to ``NORTHROUTER_OPERATOR_ALERT_EMAILS``.
"""

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from importlib import resources
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from gateway.models.tenancy import ACTIVE_MEMBERSHIP_STATUS, MANAGEMENT_ROLES, Organization, OrganizationMember
from gateway.models.tenancy import User as TenancyUser
from gateway.services.mail.mailer import Mailer
from gateway.services.mail.message import MailMessage
from gateway.services.mail.templates import _fill, _font_faces, _mark, _preheader
from gateway.services.mail.transports import sanitize_header_value
from northrouter_billing.adapter import insert_if_absent
from northrouter_billing.models import (
    CUSTOMER_NOTIFICATION_KINDS,
    OPERATOR_NOTIFICATION_KIND,
    NrNotification,
    NrNotificationOptOut,
    NrOrg,
    _money,
)
from northrouter_billing.settings import BillingSettings, current_settings

logger = logging.getLogger(__name__)

CREDITS_ADDED = "credits_added"
LOW_BALANCE = "low_balance"
CREDITS_EXHAUSTED = "credits_exhausted"
# A row whose sends all failed is tried again after a delay that starts at
# RETRY_FIRST_DELAY and doubles after each failure, up to RETRY_MAX_DELAY. A row
# still undelivered RETRY_WINDOW after it was written is given up on.
RETRY_FIRST_DELAY = timedelta(minutes=1)
RETRY_MAX_DELAY = timedelta(hours=1)
RETRY_WINDOW = timedelta(hours=72)
SWEEP_BATCH = 50
_CENT = Decimal("0.01")
# Mirrors the private namespace in src/gateway/services/health_checks/_alerts.py, duplicated rather
# than imported across domains, the way gateway/services/mail/transports.py duplicates the event
# filename; keep the literal in sync with that file.
_OPERATOR_EVENT_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://otari.ai/operator_event.v1")


def credits_text(amount: Decimal) -> str:
    """Credits as a customer reads them: ``$1,234.50``. A bare ``$`` is CAD, as on the dashboard."""
    return f"${_money(amount).quantize(_CENT, rounding=ROUND_HALF_UP):,.2f}"


def threshold_for(org: NrOrg, settings: BillingSettings) -> Decimal:
    """The organization's low-balance threshold, its own or the deployment's default."""
    return _money(org.low_balance_threshold if org.low_balance_threshold is not None else settings.low_balance_default)


def is_exhausted(balance: Decimal, settings: BillingSettings) -> bool:
    """Whether the funds gates refuse paid calls at this balance (see ``_has_minimum_available``)."""
    return balance <= 0 or balance < settings.min_available


async def enqueue(
    session: AsyncSession, *, kind: str, dedupe_key: str, org_id: uuid.UUID | None, payload: Mapping[str, Any]
) -> bool:
    """Owe one mail, once per ``dedupe_key``. Returns whether this call wrote it."""
    return await insert_if_absent(
        session,
        NrNotification,
        {
            "id": uuid.uuid4(),
            "org_id": org_id,
            "kind": kind,
            "dedupe_key": dedupe_key[:255],
            "payload_json": json.dumps(dict(payload), default=str),
            "state": "pending",
            "attempts": 0,
            "created_at": datetime.now(UTC),
        },
        ["dedupe_key"],
    )


async def alert_operator(session: AsyncSession, *, key: str, title: str, lines: Sequence[str]) -> bool:
    """Owe the operator one alert, once per ``key``, in the caller's transaction."""
    return await enqueue(
        session,
        kind=OPERATOR_NOTIFICATION_KIND,
        dedupe_key=f"operator:{key}",
        org_id=None,
        payload={"title": title, "lines": list(lines)},
    )


def _configured() -> BillingSettings | None:
    try:
        return current_settings()
    except RuntimeError:
        # A script that posts ledger entries without binding the overlay (the CAD cutover) owes no mail.
        return None


async def balance_changed(
    session: AsyncSession, *, org_id: uuid.UUID, before: Decimal, after: Decimal, cause: str
) -> None:
    """Arm, disarm and owe the low-balance and exhausted mail after the paid balance moved.

    Called by ``post_ledger`` under the organization lock. A mail is owed when the
    balance falls to or past its line while armed, and the balance rising back
    over the line re-arms it, so each crossing mails once. Running out also
    disarms the low-balance mail, so one charge that crosses both lines sends one.
    ``cause`` is the ledger entry that moved the balance, which keys the row.
    """
    settings = _configured()
    org = await session.get(NrOrg, org_id)
    if settings is None or org is None:
        return
    threshold = threshold_for(org, settings)
    falling = after < before
    payload = {"balance": str(_money(after)), "threshold": str(threshold), "floor": str(settings.min_available)}
    if is_exhausted(after, settings):
        if org.exhausted_armed and falling:
            await enqueue(
                session,
                kind=CREDITS_EXHAUSTED,
                dedupe_key=f"{CREDITS_EXHAUSTED}:{cause}",
                org_id=org.id,
                payload=payload,
            )
            org.exhausted_armed = False
            org.low_balance_armed = after > threshold
            return
    elif not org.exhausted_armed:
        org.exhausted_armed = True
    if after <= threshold:
        if org.low_balance_armed and falling:
            await enqueue(
                session, kind=LOW_BALANCE, dedupe_key=f"{LOW_BALANCE}:{cause}", org_id=org.id, payload=payload
            )
            org.low_balance_armed = False
    elif not org.low_balance_armed:
        org.low_balance_armed = True


# Recipients


async def manager_addresses(session: AsyncSession, otari_org_id: uuid.UUID, kind: str) -> list[str]:
    """The verified addresses of the organization's active owners and admins who have not opted out of ``kind``."""
    opted_out = select(NrNotificationOptOut.user_id).where(NrNotificationOptOut.kind == kind)
    rows = await session.execute(
        select(col(TenancyUser.email))
        .join(OrganizationMember, col(OrganizationMember.user_id) == col(TenancyUser.id))
        .where(
            col(OrganizationMember.organization_id) == otari_org_id,
            col(OrganizationMember.status) == ACTIVE_MEMBERSHIP_STATUS,
            col(OrganizationMember.role).in_(MANAGEMENT_ROLES),
            col(TenancyUser.is_active).is_(True),
            col(TenancyUser.email).is_not(None),
            col(TenancyUser.email_verified_at).is_not(None),
            col(TenancyUser.id).not_in(opted_out),
        )
        .order_by(col(TenancyUser.email))
    )
    return list(dict.fromkeys(email for (email,) in rows.all() if email))


# Rendering


def _load_overlay(name: str) -> str:
    return resources.files("northrouter_billing").joinpath(f"mail_templates/{name}").read_text(encoding="utf-8")


def _load_layout(name: str) -> str:
    # Core's frame, read and never edited; a test renders every overlay mail against the current one.
    return resources.files("gateway").joinpath(f"templates/email/{name}").read_text(encoding="utf-8")


def render(
    template: str, *, subject: str, values: dict[str, str], preheader: str, asset_root: str | None
) -> MailMessage:
    """Render an overlay body inside core's mail layout, as core's ``render_email`` does for its own.

    ``subject`` and ``preheader`` are used as given and are not filled: they hold
    text such as an organization's name or an alert title, which may contain
    ``{{...}}``. Filling them would raise for an unknown name or substitute a known one.
    """
    rendered_subject = sanitize_header_value(subject)
    html_document = _load_layout("_layout.html").replace("{{BODY}}", _load_overlay(f"{template}.html").rstrip("\n"))
    html_values = {name: escape(value) for name, value in values.items()}
    html_values["SUBJECT"] = escape(rendered_subject)
    html_values["PREHEADER"] = _preheader(preheader)
    html_values["MARK"] = _mark(asset_root)
    html_values["FONT_FACES"] = _font_faces(asset_root)
    text_document = _load_layout("_layout.txt").replace("{{BODY}}", _load_overlay(f"{template}.txt").rstrip("\n"))
    return MailMessage(
        subject=rendered_subject,
        html=_fill(html_document, html_values, template=f"{template}.html"),
        text=_fill(text_document, {**values, "SUBJECT": rendered_subject}, template=f"{template}.txt"),
    )


@dataclass(frozen=True)
class _Notice:
    subject: str
    headline: str
    intro: str
    action_label: str
    action_path: str


def _customer_notice(kind: str, organization: str, payload: Mapping[str, Any]) -> _Notice:
    balance = credits_text(Decimal(str(payload.get("balance", "0"))))
    if kind == CREDITS_ADDED:
        credits = credits_text(Decimal(str(payload.get("credits", "0"))))
        return _Notice(
            subject=f"{credits} of credits added to {organization}",
            headline=f"{credits} of credits added",
            intro=f"{organization}'s balance is now {balance}. Stripe emails the receipt separately.",
            action_label="Open Billing",
            action_path="/billing",
        )
    if kind == LOW_BALANCE:
        threshold = credits_text(Decimal(str(payload.get("threshold", "0"))))
        return _Notice(
            subject=f"{organization} is low on credits",
            headline="Credits are running low",
            intro=(
                f"{organization} has {balance} of credits left, at or below its {threshold} alert. "
                "Calls are refused once credits run out."
            ),
            action_label="Add credits",
            action_path="/billing",
        )
    floor = credits_text(Decimal(str(payload.get("floor", "0"))))
    return _Notice(
        subject=f"{organization} is out of credits",
        headline=f"{organization} is out of credits",
        intro=(
            f"Its balance is {balance}, below the {floor} a call needs, so new calls are refused "
            "until credits are added."
        ),
        action_label="Add credits",
        action_path="/billing",
    )


def customer_message(
    kind: str, organization: str, payload: Mapping[str, Any], mailer: Mailer, settings: BillingSettings
) -> MailMessage:
    notice = _customer_notice(kind, organization, payload)
    action = settings.billing_url if notice.action_path == "/billing" and settings.billing_url else None
    return render(
        "billing_notice",
        subject=notice.subject,
        values={
            "HEADLINE": notice.headline,
            "INTRO": notice.intro,
            "ACTION_LABEL": notice.action_label,
            "ACTION_LINK": action or mailer.link(notice.action_path),
            "ORGANIZATION": organization,
            "SETTINGS_LINK": mailer.link("/account#notifications"),
        },
        preheader=notice.intro,
        asset_root=mailer.asset_root,
    )


def _normalized_alert(payload: Mapping[str, Any]) -> tuple[str, list[str]]:
    """The title and detail lines of one operator alert, which the mail text and the event both read."""
    title = str(payload.get("title") or "Billing alert")
    lines = payload.get("lines")
    return title, [str(line) for line in lines] if isinstance(lines, list) else []


def operator_message(payload: Mapping[str, Any], mailer: Mailer) -> MailMessage:
    title, lines = _normalized_alert(payload)
    details = "\n".join(lines)
    return render(
        "billing_operator_alert",
        subject=f"[North Router billing] {title}",
        values={"HEADLINE": title, "DETAILS": details or "No further detail was recorded."},
        preheader=title,
        asset_root=mailer.asset_root,
    )


def _operator_event(row: NrNotification, payload: Mapping[str, Any], deployment: str) -> dict[str, Any]:
    """The same alert on core's machine-readable operator event schema, so a consumer reads both alike."""
    title, lines = _normalized_alert(payload)
    return {
        "schema": "otari.operator_event.v1",
        # The sweep retries a failed row for up to RETRY_WINDOW, re-rendering the same row, and
        # insert_if_absent guarantees one row per dedupe_key, so the dedupe key is the stable
        # identity of one alert; unlike the health path, no failure streak anchors it.
        "event_id": str(uuid.uuid5(_OPERATOR_EVENT_NAMESPACE, row.dedupe_key)),
        "type": "billing_operator_alert",
        "severity": "warning",
        # The row's own creation time, not now(): every retry of one alert must report the same moment.
        "occurred_at": _aware(row.created_at).isoformat(),
        "deployment": deployment,
        "data": {"key": row.dedupe_key.removeprefix("operator:"), "title": title, "lines": lines},
    }


# Sending


@dataclass
class SweepResult:
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    retrying: int = 0

    def view(self, more: bool) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "skipped": self.skipped,
            "failed": self.failed,
            "retrying": self.retrying,
            "more": more,
        }


def retry_delay(attempts: int) -> timedelta:
    """How long the sweep waits before trying a row again after its ``attempts``-th failed send."""
    # Doubling stops at 2**20 so a large attempt count cannot overflow timedelta; the maximum is reached long before.
    doublings = min(max(attempts - 1, 0), 20)
    return min(RETRY_FIRST_DELAY * (1 << doublings), RETRY_MAX_DELAY)


def _aware(moment: datetime) -> datetime:
    # SQLite returns timestamps without a time zone; every timestamp the overlay writes is UTC.
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _due(now: datetime) -> Any:
    return or_(col(NrNotification.next_attempt_at).is_(None), col(NrNotification.next_attempt_at) <= now)


async def _claim(session: AsyncSession, tried: set[uuid.UUID], now: datetime) -> NrNotification | None:
    query = (
        select(NrNotification)
        .where(NrNotification.state == "pending", NrNotification.id.not_in(tried), _due(now))
        # Mail never tried goes before mail that failed before, so one bad row holds up nothing.
        .order_by(NrNotification.attempts, NrNotification.created_at)
    )
    if session.get_bind().dialect.name == "postgresql":
        # Two sweeps at once each take different rows.
        query = query.with_for_update(skip_locked=True)
    return await session.scalar(query.limit(1))


async def _reclaim(session: AsyncSession, row_id: uuid.UUID) -> NrNotification | None:
    """Load and lock one row again after a rollback, or ``None`` if another sweep has it or it is no longer pending."""
    query = (
        select(NrNotification)
        .where(NrNotification.id == row_id, NrNotification.state == "pending")
        .execution_options(populate_existing=True)
    )
    if session.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    return await session.scalar(query)


async def _skip_reason(session: AsyncSession, row: NrNotification, settings: BillingSettings) -> str | None:
    """Why a balance mail is no longer worth sending, or ``None`` to send it.

    Skipping one for a suspended organization arms its kind again, so the next fall
    in balance after the organization is reactivated sends it.
    """
    if row.kind not in (LOW_BALANCE, CREDITS_EXHAUSTED) or row.org_id is None:
        return None
    org = await session.get(NrOrg, row.org_id, populate_existing=True)
    if org is None:
        return "organization is gone"
    if org.status != "active":
        # Suspended (a dispute, or an operator): it cannot add credits, and the operator was told.
        if row.kind == LOW_BALANCE:
            org.low_balance_armed = True
        else:
            org.exhausted_armed = True
        return "organization is suspended"
    balance = _money(org.balance)
    if row.kind == CREDITS_EXHAUSTED and not is_exhausted(balance, settings):
        return "credits were added before it was sent"
    if row.kind == LOW_BALANCE and balance > threshold_for(org, settings):
        return "credits were added before it was sent"
    if row.kind == LOW_BALANCE and is_exhausted(balance, settings):
        # A charge in two currencies posts two rows, and each can cross a line: the
        # credits-exhausted mail covers this one.
        return "credits are exhausted, and the credits-exhausted mail covers it"
    return None


async def _deliver(
    session: AsyncSession, row: NrNotification, mailer: Mailer, settings: BillingSettings
) -> tuple[str, str | None]:
    """Send one row; returns the state it ends in and why, when that is not ``sent``."""
    if not mailer.can_deliver_links:
        return "skipped", "mail is not configured on this deployment"
    payload = json.loads(row.payload_json)
    if row.kind == OPERATOR_NOTIFICATION_KIND:
        recipients = list(settings.operator_alert_emails)
        if not recipients:
            return "skipped", "NORTHROUTER_OPERATOR_ALERT_EMAILS is not set"
        # The deployment, named the way core names it: the host the mail's links point at.
        deployment = urlsplit(mailer.asset_root or "").hostname or "this deployment"
        message = replace(operator_message(payload, mailer), event=_operator_event(row, payload, deployment))
    else:
        reason = await _skip_reason(session, row, settings)
        if reason is not None:
            return "skipped", reason
        org = await session.get(NrOrg, row.org_id) if row.org_id is not None else None
        organization = await session.get(Organization, org.otari_org_id) if org is not None else None
        if org is None or organization is None:
            return "skipped", "organization is gone"
        recipients = await manager_addresses(session, org.otari_org_id, row.kind)
        if not recipients:
            return "skipped", "no owner or admin with a verified address wants it"
        message = customer_message(row.kind, organization.name, payload, mailer, settings)
    deliveries = [await mailer.send(to=recipient, message=message) for recipient in recipients]
    failures = [delivery.reason or "not delivered" for delivery in deliveries if not delivery.delivered]
    if len(failures) < len(deliveries):
        # Sent to someone: not retried, so nobody who got it gets it twice.
        return "sent", f"{len(failures)} of {len(deliveries)} not delivered: {failures[0]}" if failures else None
    return "retry", failures[0] if failures else "not delivered"


def _schedule_retry(row: NrNotification, now: datetime) -> bool:
    """Count a failed send and set when to try again. Returns ``False`` when the row is given up on.

    The last retry is moved to the end of the window, so a row is always tried once
    at the moment its window closes before it is given up on.
    """
    row.attempts += 1
    give_up_at = _aware(row.created_at) + RETRY_WINDOW
    if now >= give_up_at:
        row.next_attempt_at = None
        return False
    row.next_attempt_at = min(now + retry_delay(row.attempts), give_up_at)
    return True


async def sweep(
    session: AsyncSession,
    mailer: Mailer,
    settings: BillingSettings,
    *,
    limit: int = SWEEP_BATCH,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Send up to ``limit`` pending mails that are due, committing each, so a crash never sends one twice.

    A row whose sends all failed is tried again later (see ``retry_delay``) and is
    marked ``failed`` when a send fails ``RETRY_WINDOW`` or more after the row was written.
    """
    now = now or datetime.now(UTC)
    result = SweepResult()
    tried: set[uuid.UUID] = set()
    for _ in range(limit):
        row = await _claim(session, tried, now)
        if row is None:
            await session.commit()
            return result.view(more=False)
        row_id = row.id
        tried.add(row_id)
        try:
            state, detail = await _deliver(session, row, mailer, settings)
        except Exception as exc:
            logger.exception("Billing notification %s could not be prepared", row_id)
            state, detail = "retry", f"{type(exc).__name__}: {exc}"
            # A database error aborts the transaction on PostgreSQL, and recording the
            # retry in it would fail on every sweep, leaving the row first in line for
            # good. Roll back, then load and lock the row again in a new transaction.
            await session.rollback()
            reclaimed = await _reclaim(session, row_id)
            if reclaimed is None:
                continue
            row = reclaimed
        if state == "retry":
            if _schedule_retry(row, now):
                state = "pending"
                result.retrying += 1
                logger.warning(
                    "Billing notification %s (%s) not delivered on attempt %d, next try at %s: %s",
                    row.id,
                    row.kind,
                    row.attempts,
                    row.next_attempt_at,
                    detail,
                )
            else:
                state = "failed"
                result.failed += 1
                logger.error(
                    "Billing notification %s (%s) gave up after %d attempts over %s: %s",
                    row.id,
                    row.kind,
                    row.attempts,
                    RETRY_WINDOW,
                    detail,
                )
        elif state == "sent":
            result.sent += 1
            row.sent_at = now
        else:
            result.skipped += 1
            logger.info("Billing notification %s (%s) skipped: %s", row.id, row.kind, detail)
        row.state = state
        row.last_error = detail[:500] if detail else None
        await session.commit()
    # A row that failed in this sweep, or is waiting out its retry delay, does not count as more to do now.
    untried = await session.scalar(
        select(NrNotification.id)
        .where(NrNotification.state == "pending", NrNotification.id.not_in(tried), _due(now))
        .limit(1)
    )
    return result.view(more=untried is not None)


__all__ = [
    "CREDITS_ADDED",
    "CREDITS_EXHAUSTED",
    "CUSTOMER_NOTIFICATION_KINDS",
    "LOW_BALANCE",
    "alert_operator",
    "balance_changed",
    "enqueue",
    "manager_addresses",
    "retry_delay",
    "sweep",
    "threshold_for",
]
