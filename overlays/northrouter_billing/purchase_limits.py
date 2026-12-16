"""Purchase limits by account history: how much an organization may buy, worked out when it is needed.

Every organization starts on the first tier of ``NORTHROUTER_PURCHASE_TIERS`` and moves up
as its purchases settle: a purchase counts once it is ``NORTHROUTER_PURCHASE_SETTLE_DAYS``
old, minus what refunds took back. A purchase that was ever disputed, even if the dispute
was won, or that had a Radar early fraud warning never counts. An organization is held on
the first tier while a purchase is still disputed (a dispute open or lost), and for good
once a purchase has had an early fraud warning. An operator override replaces the
automatic tier until it expires or is removed. An override set before a purchase was
disputed or had an early fraud warning can still lower the limit, but no longer raises
it: the operator sets a new override once they have looked at the organization.

A tier gives two limits: the most one checkout may buy, and the most the organization may
buy in the last ``NORTHROUTER_PURCHASE_WINDOW_DAYS``. The window counts every purchase at
the credits it granted (a refund frees no room) and every checkout still open, so several
sessions opened at once cannot each fit the room left and then all be paid.

Nothing here is stored: the tier is read from ``nr_stripe_payments`` each time, so there is
no value to fall out of date and no cron. Nothing here commits.
"""

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from northrouter_billing.adapter import _utc
from northrouter_billing.models import NrOrg, NrPurchaseLimitEvent, NrStripeCheckout, NrStripePayment, _money
from northrouter_billing.settings import BillingSettings, PurchaseTier

_ZERO = _money(0)


@dataclass(frozen=True)
class PurchaseLimitOverride:
    """An operator's override as stored on ``nr_orgs``: a tier of the ladder, or explicit amounts."""

    tier: int | None
    per_purchase: Decimal | None
    window: Decimal | None
    expires_at: datetime | None
    set_at: datetime | None = None
    """When an operator set it, from ``nr_purchase_limit_events``; ``None`` when no record of it is found."""

    def applies(self, now: datetime) -> bool:
        return self.expires_at is None or self.expires_at > now

    def amounts(self, tiers: tuple[PurchaseTier, ...]) -> tuple[Decimal, Decimal] | None:
        """The per-purchase and window amounts it sets; ``None`` if the stored values are incomplete."""
        if self.tier is not None:
            # A tier the ladder no longer has is read as its top tier. The routes never store a negative
            # tier; one written to the database directly is read as the first tier, never the top.
            chosen = tiers[max(0, min(self.tier, len(tiers) - 1))]
            return chosen.per_purchase, chosen.window
        if self.per_purchase is not None and self.window is not None:
            return self.per_purchase, self.window
        return None

    def view(self, now: datetime, *, superseded: bool) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "per_purchase_max": _amount(self.per_purchase),
            "window_max": _amount(self.window),
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
            "set_at": self.set_at.isoformat() if self.set_at is not None else None,
            "active": self.applies(now),
            "superseded": superseded,
        }


def override_of(org: NrOrg) -> PurchaseLimitOverride | None:
    """The override stored on ``org``, expired or not; ``None`` when there is none."""
    if org.purchase_limit_tier is None and org.purchase_limit_per_purchase is None:
        return None
    return PurchaseLimitOverride(
        tier=org.purchase_limit_tier,
        per_purchase=_money(org.purchase_limit_per_purchase) if org.purchase_limit_per_purchase is not None else None,
        window=_money(org.purchase_limit_window) if org.purchase_limit_window is not None else None,
        expires_at=_utc(org.purchase_limit_expires_at) if org.purchase_limit_expires_at is not None else None,
    )


@dataclass(frozen=True)
class PurchaseLimit:
    """An organization's purchase limits at one moment, and how much of its window is used."""

    automatic_tier: int
    """The tier its history earns, whether or not an override replaces it."""
    settled: Decimal
    """The settled purchases the automatic tier is worked out from."""
    held_by_dispute: bool
    """Whether a purchase still disputed holds it on the first tier."""
    held_by_fraud_warning: bool
    """Whether a purchase with a Radar early fraud warning holds it on the first tier."""
    override: PurchaseLimitOverride | None
    """The stored override, if any, expired or not."""
    override_superseded: bool
    """Whether the override was set before a purchase was disputed or had an early fraud warning.
    Such an override can only lower the limit."""
    override_in_force: bool
    """Whether the override replaces the automatic tier now: it has not expired and is not superseded."""
    override_lowering: bool
    """Whether a superseded override lowers the limit below the automatic tier's now."""
    per_purchase_max: Decimal
    window_max: Decimal
    window_days: int
    purchased_in_window: Decimal
    open_checkouts: Decimal
    room_frees_at: datetime | None
    """When the organization can next buy the minimum purchase, if it cannot now: when enough purchases or
    checkouts stop counting, or purchases settle into a higher tier. ``None`` when it can buy now, or when
    no date can be given."""

    @property
    def window_used(self) -> Decimal:
        return _money(self.purchased_in_window + self.open_checkouts)

    @property
    def window_remaining(self) -> Decimal:
        return max(_ZERO, _money(self.window_max - self.window_used))

    @property
    def max_purchase(self) -> Decimal:
        """The most the next checkout may buy: the per-purchase maximum or the room left, whichever is smaller.

        Rounded down to whole credits, which is all a checkout can buy.
        """
        return _whole(min(self.per_purchase_max, self.window_remaining))

    def customer_view(self, minimum: Decimal) -> dict[str, Any]:
        """What ``/me/config`` shows: the limit in force and the room left, never the tier or how to reach the next."""
        return {
            "window_days": self.window_days,
            "per_purchase_max": f"{self.per_purchase_max:.2f}",
            "window_max": f"{self.window_max:.2f}",
            "window_used": f"{self.window_used:.2f}",
            "window_remaining": f"{self.window_remaining:.2f}",
            "room_frees_at": self.room_frees_at.isoformat() if self.room_frees_at is not None else None,
        }

    def operator_view(self, now: datetime, minimum: Decimal) -> dict[str, Any]:
        return {
            "automatic_tier": self.automatic_tier,
            "settled_credits": f"{self.settled:.2f}",
            "held_by_dispute": self.held_by_dispute,
            "held_by_fraud_warning": self.held_by_fraud_warning,
            "override": (
                self.override.view(now, superseded=self.override_superseded) if self.override is not None else None
            ),
            "source": "override" if self.override_in_force else "automatic",
            **self.customer_view(minimum),
            "purchased_in_window": f"{self.purchased_in_window:.2f}",
            "open_checkouts": f"{self.open_checkouts:.2f}",
            "max_purchase": f"{self.max_purchase:.2f}",
        }

    def reached(self, minimum: Decimal) -> bool:
        """Whether the room left is below the smallest purchase, so nothing can be bought until room frees up."""
        return self.max_purchase < minimum

    def refusal(self, amount: Decimal, minimum: Decimal) -> str:
        """Why a checkout of ``amount`` is refused, kept short. It never says how to reach a higher limit."""
        if amount > self.per_purchase_max:
            return "This amount is above your organization's current purchase limit."
        if self.reached(minimum):
            text = "Your organization has reached its purchase limit for now."
            if self.room_frees_at is not None:
                text += f" You can add more credits starting {_date(self.room_frees_at)}."
            return text
        return f"Your organization can add up to {dollars(self.max_purchase)} of credits for now."


@dataclass(frozen=True)
class _Recent:
    """A purchase in the window."""

    credits: Decimal
    """What it counts in the window: the credits it granted, refunded or not."""
    settles: Decimal
    """What it adds to the settled purchases once it is old enough: its net credits, or nothing if flagged."""
    created_at: datetime


def _whole(value: Decimal) -> Decimal:
    """Rounded down to whole credits, which is all a checkout can buy."""
    return _money(value.to_integral_value(rounding=ROUND_FLOOR))


def _amount(value: Decimal | None) -> str | None:
    return f"{value:.2f}" if value is not None else None


def dollars(value: Decimal) -> str:
    """An amount of credits as the dashboard writes it: ``$40``, or ``$12.50``. One credit is one dollar."""
    return f"${value:,.0f}" if value == value.to_integral_value() else f"${value:,.2f}"


def _date(value: datetime) -> str:
    """``Jan 9, 2027``, as the dashboard writes dates."""
    return f"{value:%b} {value.day}, {value.year}"


def automatic_tier(tiers: tuple[PurchaseTier, ...], settled: Decimal, *, held: bool) -> int:
    """The highest tier ``settled`` reaches, or the first while ``held``."""
    if held:
        return 0
    reached = 0
    for index, tier in enumerate(tiers):
        if settled >= tier.settled:
            reached = index
    return reached


async def settled_credits(db: AsyncSession, settings: BillingSettings, org_id: uuid.UUID, now: datetime) -> Decimal:
    """Credits of the organization's purchases old enough to count, net of refunds.

    A purchase ever disputed, or with an early fraud warning, never counts.
    """
    settled_before = now - timedelta(days=settings.purchase_settle_days)
    total = await db.scalar(
        select(func.coalesce(func.sum(NrStripePayment.credits_granted - NrStripePayment.credits_reversed), 0)).where(
            NrStripePayment.org_id == org_id,
            NrStripePayment.livemode == settings.stripe_livemode,
            NrStripePayment.created_at <= settled_before,
            NrStripePayment.dispute_opened_at.is_(None),
            NrStripePayment.early_fraud_warning_at.is_(None),
        )
    )
    return max(_ZERO, _money(total or 0))


@dataclass(frozen=True)
class _Flags:
    """What the organization's purchases say about fraud, for the hold and for an older override."""

    disputed: bool
    """A purchase is still disputed (a dispute open or lost)."""
    warned: bool
    """A purchase has had an early fraud warning."""
    flagged_at: datetime | None
    """When the overlay last recorded a dispute or an early fraud warning on a purchase, a won dispute included.

    This is the overlay's own clock, the same clock an override's ``set_at`` is read from. Stripe's
    times for the dispute or warning can be earlier than an override an operator set while the
    webhook was still on its way, and that override must still be set aside.
    """


async def _flags(db: AsyncSession, settings: BillingSettings, org_id: uuid.UUID) -> _Flags:
    disputed, warning_at, recorded_at = (
        await db.execute(
            select(
                func.max(case((NrStripePayment.disputed.is_(True), 1), else_=0)),
                func.max(NrStripePayment.early_fraud_warning_at),
                func.max(NrStripePayment.fraud_recorded_at),
            ).where(NrStripePayment.org_id == org_id, NrStripePayment.livemode == settings.stripe_livemode)
        )
    ).one()
    return _Flags(
        disputed=bool(disputed),
        warned=warning_at is not None,
        flagged_at=_utc(recorded_at) if recorded_at is not None else None,
    )


async def _override_set_at(db: AsyncSession, org_id: uuid.UUID) -> datetime | None:
    """When the stored override was set: the organization's latest override change, if it set one."""
    latest = (
        await db.execute(
            select(NrPurchaseLimitEvent.action, NrPurchaseLimitEvent.created_at)
            .where(NrPurchaseLimitEvent.org_id == org_id)
            # Override changes are made under the organization's row lock, so times do not tie in
            # practice; the id makes the order the same on every read if they ever do.
            .order_by(NrPurchaseLimitEvent.created_at.desc(), NrPurchaseLimitEvent.id.desc())
            .limit(1)
        )
    ).first()
    return _utc(latest.created_at) if latest is not None and latest.action == "set" else None


async def purchase_limit(
    db: AsyncSession,
    settings: BillingSettings,
    org: NrOrg,
    now: datetime,
    *,
    releasing: uuid.UUID | None = None,
    count_open_checkouts: bool = True,
) -> PurchaseLimit:
    """``org``'s limits at ``now``, and when it can next buy if it cannot now.

    ``releasing`` is a person whose own open checkouts are left out of the count. A checkout that
    person starts expires their open ones first when it needs their room (``create_checkout``), so
    what they are shown does not count checkouts they abandoned. Under ``lock_checkouts`` on
    PostgreSQL, checkouts started at the same time see each other.

    With ``count_open_checkouts`` false, only credited purchases fill the window: what an alert
    about a full window needs, since an open checkout may never be paid.
    """
    tiers = settings.purchase_tiers
    # Open checkouts are read before payments. Crediting does not take lock_checkouts, so a checkout
    # credited between the two reads is then counted twice, as open and as paid, rather than not at all.
    checkouts = (
        (
            await db.execute(
                select(NrStripeCheckout.credits, NrStripeCheckout.expires_at, NrStripeCheckout.user_id).where(
                    NrStripeCheckout.org_id == org.id,
                    NrStripeCheckout.livemode == settings.stripe_livemode,
                    NrStripeCheckout.fulfilled_at.is_(None),
                    NrStripeCheckout.expires_at > now,
                )
            )
        ).all()
        if count_open_checkouts
        else []
    )
    settled = await settled_credits(db, settings, org.id, now)
    flags = await _flags(db, settings, org.id)
    override = override_of(org)
    if override is not None:
        override = replace(override, set_at=await _override_set_at(db, org.id))
    # An override with no record of when it was set is treated as older than any flag.
    superseded = (
        override is not None
        and flags.flagged_at is not None
        and (override.set_at is None or override.set_at <= flags.flagged_at)
    )
    settle = timedelta(days=settings.purchase_settle_days)
    window_length = timedelta(days=settings.purchase_window_days)
    recent = [
        _Recent(
            credits=_money(granted),
            # What it adds to the settled purchases once it is old enough: nothing if it was flagged.
            settles=_money(granted - reversed_) if disputed_at is None and warned_at is None else _ZERO,
            created_at=_utc(created),
        )
        for granted, reversed_, created, disputed_at, warned_at in (
            await db.execute(
                select(
                    NrStripePayment.credits_granted,
                    NrStripePayment.credits_reversed,
                    NrStripePayment.created_at,
                    NrStripePayment.dispute_opened_at,
                    NrStripePayment.early_fraud_warning_at,
                ).where(
                    NrStripePayment.org_id == org.id,
                    NrStripePayment.livemode == settings.stripe_livemode,
                    NrStripePayment.created_at > now - window_length,
                )
            )
        ).all()
    ]
    opens = [(_money(credits), _utc(expires)) for credits, expires, user_id in checkouts if user_id != releasing]

    def limits_at(at: datetime) -> tuple[int, Decimal, Decimal, bool, bool]:
        """The automatic tier, the per-purchase and window maximums, whether the override is in force,
        and whether a superseded override lowers the limit.

        ``at`` is now or later: purchases settle and overrides expire as time passes. Settled purchases
        are those at ``now`` plus the ones in the window that are old enough by ``at``; the window is at
        least as long as the settling period, so no purchase that can still settle is outside it.
        """
        settled_then = settled + sum(
            (purchase.settles for purchase in recent if now - settle < purchase.created_at <= at - settle), _ZERO
        )
        tier_index = automatic_tier(tiers, settled_then, held=flags.disputed or flags.warned)
        automatic = (min(tiers[tier_index].per_purchase, settings.purchase_max), tiers[tier_index].window)
        per_purchase, window = tiers[tier_index].per_purchase, tiers[tier_index].window
        amounts = override.amounts(tiers) if override is not None and override.applies(at) else None
        if amounts is not None and superseded:
            # Set before a dispute or early fraud warning: it can still lower the limit, but not raise it.
            per_purchase, window = min(per_purchase, amounts[0]), min(window, amounts[1])
        elif amounts is not None:
            per_purchase, window = amounts
        # The deployment's ceiling applies to every organization, an override included. A tier above it
        # is read as the ceiling: NORTHROUTER_STRIPE_MAX_PURCHASE_CAD is at most the max grant.
        per_purchase = min(per_purchase, settings.purchase_max)
        in_force = amounts is not None and not superseded
        lowering = amounts is not None and superseded and (per_purchase, window) != automatic
        return tier_index, per_purchase, window, in_force, lowering

    def most_at(at: datetime) -> Decimal:
        """The most one checkout could buy at ``at`` if nothing else were bought until then."""
        _tier, per_purchase, window, _in_force, _lowering = limits_at(at)
        used = sum((purchase.credits for purchase in recent if purchase.created_at > at - window_length), _ZERO)
        used += sum((credits for credits, expires in opens if expires > at), _ZERO)
        return _whole(min(per_purchase, max(_ZERO, window - used)))

    # When the next minimum purchase is possible. The limit changes only when a purchase leaves the
    # window or settles, a checkout expires or the override expires, so those are the times to try.
    next_purchase_at = None
    if most_at(now) < settings.purchase_min:
        changes = {purchase.created_at + window_length for purchase in recent}
        changes |= {purchase.created_at + settle for purchase in recent if purchase.settles > 0}
        changes |= {expires for _credits, expires in opens}
        if override is not None and override.expires_at is not None:
            changes.add(override.expires_at)
        next_purchase_at = next(
            (at for at in sorted(changes) if at > now and most_at(at) >= settings.purchase_min), None
        )

    tier_index, per_purchase, window, in_force, lowering = limits_at(now)
    return PurchaseLimit(
        automatic_tier=tier_index,
        settled=settled,
        held_by_dispute=flags.disputed,
        held_by_fraud_warning=flags.warned,
        override=override,
        override_superseded=superseded,
        override_in_force=in_force,
        override_lowering=lowering,
        per_purchase_max=_money(per_purchase),
        window_max=_money(window),
        window_days=settings.purchase_window_days,
        purchased_in_window=_money(sum((purchase.credits for purchase in recent), _ZERO)),
        open_checkouts=_money(sum((credits for credits, _expires in opens), _ZERO)),
        room_frees_at=next_purchase_at,
    )
