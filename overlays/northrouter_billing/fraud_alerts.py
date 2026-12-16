"""Operator alerts about possible card fraud and about purchase limits.

The alerts themselves change nothing; they tell an operator what to look at. (Recording an
early fraud warning, which ``purchases.apply_early_fraud_warning`` does before its alert,
holds the organization at the first purchase-limit tier.) They go through the alert outbox,
in the caller's transaction.

- A Radar early fraud warning on a purchase.
- A card already tied to a dispute or an early fraud warning paying for another
  organization, which is how one person using several organizations shows.
- A purchase filling an organization's purchase window, at most once per organization
  per window period, so an operator can raise a customer's limit by hand.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import case, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from northrouter_billing import notifications
from northrouter_billing.models import NrOrg, NrStripePayment
from northrouter_billing.purchase_limits import PurchaseLimit, dollars
from northrouter_billing.stripe_client import StripeClient, StripeError, object_id

logger = logging.getLogger(__name__)

# How many other purchases with the same card an alert lists.
SAME_CARD_LISTED = 20

_FLAGGED = or_(NrStripePayment.dispute_opened_at.is_not(None), NrStripePayment.early_fraud_warning_at.is_not(None))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def charge_fingerprint(charge: Any) -> str | None:
    """The card fingerprint of a charge, or ``None`` for a charge not paid by card."""
    card = _mapping(_mapping(_mapping(charge).get("payment_method_details")).get("card"))
    fingerprint = card.get("fingerprint")
    return fingerprint[:255] if isinstance(fingerprint, str) and fingerprint else None


def session_fingerprint(session: Mapping[str, Any]) -> str | None:
    """The card fingerprint of a Checkout Session read with ``payment_intent.latest_charge`` expanded."""
    return charge_fingerprint(_mapping(session.get("payment_intent")).get("latest_charge"))


async def remember_card(client: StripeClient, payment: NrStripePayment, charge: Any) -> None:
    """Fill in the card of a payment credited without it, from its charge (an id or the charge itself).

    The card only adds detail to an alert. If Stripe cannot return the charge, the card stays
    unknown and the dispute or warning is applied without it.
    """
    if payment.card_fingerprint is not None:
        return
    if not isinstance(charge, Mapping):
        charge_id = object_id(charge)
        if charge_id is None:
            return
        try:
            charge = await client.get(f"/v1/charges/{charge_id}")
        except StripeError as exc:
            logger.warning("Could not read charge %s for its card: %s", charge_id, exc)
            return
    payment.card_fingerprint = charge_fingerprint(charge)


def unspent_at_most(payment: NrStripePayment, org: NrOrg) -> Decimal:
    """An upper bound on the purchase's credits still unspent.

    Purchased credits join the organization's general balance, so what is left of one
    purchase is not recorded: it is at most what the purchase added, net of reversals,
    and at most the balance.
    """
    net = Decimal(payment.credits_granted) - Decimal(payment.credits_reversed)
    return max(Decimal("0"), min(net, Decimal(org.balance)))


async def same_card_elsewhere(
    db: AsyncSession, payment: NrStripePayment, *, flagged_only: bool = False
) -> tuple[list[tuple[NrStripePayment, NrOrg]], bool]:
    """Up to ``SAME_CARD_LISTED`` other organizations' purchases paid by the payment's card, and whether
    there are more.

    Those disputed or with an early fraud warning come first, then the newest, so a long history of
    ordinary purchases never hides one tied to fraud.
    """
    if payment.card_fingerprint is None:
        return [], False
    query = (
        select(NrStripePayment, NrOrg)
        .join(NrOrg, NrOrg.id == NrStripePayment.org_id)
        .where(
            NrStripePayment.card_fingerprint == payment.card_fingerprint,
            NrStripePayment.org_id != payment.org_id,
            NrStripePayment.livemode.is_(payment.livemode),
        )
        .order_by(case((_FLAGGED, 0), else_=1), NrStripePayment.created_at.desc())
        .limit(SAME_CARD_LISTED + 1)
    )
    if flagged_only:
        query = query.where(_FLAGGED)
    rows = [(row, org) for row, org in (await db.execute(query)).all()]
    return rows[:SAME_CARD_LISTED], len(rows) > SAME_CARD_LISTED


_MORE_NOT_LISTED = "- More purchases with this card are not listed."


def _day(value: datetime | None) -> str:
    return value.date().isoformat() if value is not None else "unknown"


def _flags(payment: NrStripePayment) -> str:
    flags = []
    if payment.dispute_opened_at is not None:
        flags.append(f"disputed {_day(payment.dispute_opened_at)}")
    if payment.early_fraud_warning_at is not None:
        flags.append(f"early fraud warning {_day(payment.early_fraud_warning_at)}")
    return f" ({', '.join(flags)})" if flags else ""


def _purchase_line(payment: NrStripePayment, org: NrOrg) -> str:
    return (
        f"- Organization {org.otari_org_id}: {dollars(Decimal(payment.credits_granted))} on "
        f"{_day(payment.created_at)}, PaymentIntent {payment.payment_intent_id}, "
        f"organization {org.status}{_flags(payment)}"
    )


async def same_card_lines(db: AsyncSession, payment: NrStripePayment) -> list[str]:
    """Lines for an alert about a payment: the other organizations its card paid for, if any."""
    if payment.card_fingerprint is None:
        return ["", "The card that paid is not known, so other organizations it paid for cannot be listed."]
    others, more = await same_card_elsewhere(db, payment)
    if not others:
        return ["", "This card has not paid for any other organization."]
    return [
        "",
        "The same card also paid for these organizations' purchases:",
        *(_purchase_line(row, org) for row, org in others),
        *([_MORE_NOT_LISTED] if more else []),
    ]


async def alert_card_reused(db: AsyncSession, payment: NrStripePayment, org: NrOrg) -> bool:
    """Alert when a card tied to a dispute or early fraud warning pays for another organization."""
    flagged, more = await same_card_elsewhere(db, payment, flagged_only=True)
    if not flagged:
        return False
    logger.warning(
        "Stripe payment %s on organization %s used a card tied to fraud on another organization",
        payment.payment_intent_id,
        org.otari_org_id,
    )
    return await notifications.alert_operator(
        db,
        key=f"card-reused:{payment.checkout_session_id}",
        title="A card tied to fraud paid for another organization",
        lines=[
            f"Organization: {org.otari_org_id}",
            f"Purchase: {dollars(Decimal(payment.credits_granted))} of credits, "
            f"PaymentIntent {payment.payment_intent_id}",
            f"Credits from it still unspent: at most {dollars(unspent_at_most(payment, org))}",
            "",
            "The same card paid for these purchases, which were disputed or had an early fraud warning:",
            *(_purchase_line(row, other) for row, other in flagged),
            *([_MORE_NOT_LISTED] if more else []),
            "",
            *_actions(org),
        ],
    )


def limit_lines(limit: PurchaseLimit, now: datetime) -> list[str]:
    """Lines for a dispute or fraud-warning alert: the organization's purchase limit now, and why."""
    lines = [
        "",
        f"Purchase limit now: {dollars(limit.per_purchase_max)} per purchase and "
        f"{dollars(limit.window_max)} per {limit.window_days} days.",
    ]
    if limit.override is not None and limit.override_in_force:
        # Set after every dispute and fraud warning recorded so far, so the hold does not apply.
        lines.append(
            f"This is the operator's override set on {_day(limit.override.set_at)}, which replaces the "
            "automatic tier. It was set after the organization's disputes and early fraud warnings were "
            "recorded. Remove it or set a lower one if this changes the decision."
        )
    elif limit.held_by_fraud_warning:
        lines.append(
            "The organization is held at the first tier because a purchase had an early fraud warning. "
            "The hold stays until an operator sets an override."
        )
    elif limit.held_by_dispute:
        lines.append("The organization is held at the first tier while a purchase is disputed.")
    if limit.override is not None and limit.override_superseded and limit.override.applies(now):
        set_on = _day(limit.override.set_at)
        lines.append(
            f"The operator's override set on {set_on} was set before this. It now only lowers the limit "
            "and does not raise it. Set a new override to raise the limit again."
        )
    return lines


async def alert_early_fraud_warning(
    db: AsyncSession, payment: NrStripePayment, org: NrOrg, warning: Mapping[str, Any], limit: PurchaseLimit
) -> bool:
    """Tell the operator Radar warned that a purchase may be fraudulent, once per warning."""
    warning_id = object_id(warning) or "unknown"
    fraud_type = str(warning.get("fraud_type") or "unknown")
    actionable = warning.get("actionable")
    return await notifications.alert_operator(
        db,
        key=f"early-fraud-warning:{warning_id}",
        title="Radar warned that a purchase may be fraudulent",
        lines=[
            f"Early fraud warning: {warning_id}",
            f"Fraud type: {fraud_type}",
            f"Can still be refunded to avoid a dispute: {'yes' if actionable else 'no'}",
            f"Organization: {org.otari_org_id} ({org.status})",
            f"Purchase: {dollars(Decimal(payment.credits_granted))} of credits on {_day(payment.created_at)}, "
            f"PaymentIntent {payment.payment_intent_id}",
            f"Credits from it still unspent: at most {dollars(unspent_at_most(payment, org))}",
            *await same_card_lines(db, payment),
            *limit_lines(limit, datetime.now(UTC)),
            "",
            "These warnings usually arrive days or weeks before a dispute. The organization's status and",
            "credits have not been changed.",
            *_actions(org),
        ],
    )


def _actions(org: NrOrg) -> Sequence[str]:
    return (
        "Consider:",
        f"- Suspending the organization: POST /orgs/{org.otari_org_id}/status",
        "- Refunding the purchase in the Stripe Dashboard. A refund before a dispute avoids the dispute fee,",
        "  and takes the refunded share of the credits back automatically.",
        f"- Lowering its purchase limit: PUT /orgs/{org.otari_org_id}/purchase-limits",
    )


def window_period(now: datetime, window_days: int) -> int:
    """Which window period ``now`` is in: limit alerts are sent at most once per organization per period."""
    return now.toordinal() // window_days


async def alert_limit_reached(db: AsyncSession, org: NrOrg, limit: PurchaseLimit, now: datetime) -> bool:
    """Tell the operator a purchase filled an organization's window, at most once per window period."""
    if limit.override_in_force:
        tier = "an operator's override"
    elif limit.override_lowering:
        tier = (
            f"tier {limit.automatic_tier}, lowered by an operator's override set before a dispute or "
            "early fraud warning"
        )
    else:
        tier = f"tier {limit.automatic_tier}"
    return await notifications.alert_operator(
        db,
        key=f"limit-reached:{org.id}:{window_period(now, limit.window_days)}",
        title="An organization reached its purchase limit",
        lines=[
            f"Organization: {org.otari_org_id}",
            f"Limit: {tier}, {dollars(limit.per_purchase_max)} per purchase and "
            f"{dollars(limit.window_max)} per {limit.window_days} days",
            f"Bought in the last {limit.window_days} days: {dollars(limit.window_used)}",
            f"Settled purchases: {dollars(limit.settled)}",
            f"More can be bought from: {limit.room_frees_at.isoformat() if limit.room_frees_at else 'unknown'}",
            "",
            "To let this customer buy more now, set an override with a reason:",
            f"PUT /orgs/{org.otari_org_id}/purchase-limits",
            "Set NORTHROUTER_PURCHASE_LIMIT_ALERTS=false to stop these alerts.",
        ],
    )
