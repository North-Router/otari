"""Purchase limits by account history: how much an organization may buy, worked out when it is needed.

Every organization starts on the first tier of ``NORTHROUTER_PURCHASE_TIERS`` and moves up
as its purchases settle: a purchase counts once it is ``NORTHROUTER_PURCHASE_SETTLE_DAYS``
old, minus what refunds took back. A purchase that was ever disputed, even if the dispute
was won, or that had a Radar early fraud warning never counts. An organization is held on
the first tier while a purchase is still disputed (a dispute open or lost), and for good
once a purchase has had an early fraud warning. An operator override replaces the
automatic tier until it expires or is removed.

A tier gives two limits: the most one checkout may buy, and the most the organization may
buy in the last ``NORTHROUTER_PURCHASE_WINDOW_DAYS``. The window counts every purchase at
the credits it granted (a refund frees no room) and every checkout still open, so several
sessions opened at once cannot each fit the room left and then all be paid.

Nothing here is stored: the tier is read from ``nr_stripe_payments`` each time, so there is
no value to fall out of date and no cron. Nothing here commits.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from northrouter_billing.adapter import _utc
from northrouter_billing.models import NrOrg, NrStripeCheckout, NrStripePayment, _money
from northrouter_billing.settings import BillingSettings, PurchaseTier

_ZERO = _money(0)


@dataclass(frozen=True)
class PurchaseLimitOverride:
    """An operator's override as stored on ``nr_orgs``: a tier of the ladder, or explicit amounts."""

    tier: int | None
    per_purchase: Decimal | None
    window: Decimal | None
    expires_at: datetime | None

    def applies(self, now: datetime) -> bool:
        return self.expires_at is None or self.expires_at > now

    def view(self, now: datetime) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "per_purchase_max": _amount(self.per_purchase),
            "window_max": _amount(self.window),
            "expires_at": self.expires_at.isoformat() if self.expires_at is not None else None,
            "active": self.applies(now),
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
    """The stored override, if any; ``override.applies`` says whether it is in force."""
    per_purchase_max: Decimal
    window_max: Decimal
    window_days: int
    purchased_in_window: Decimal
    open_checkouts: Decimal
    room_frees_at: datetime | None
    """When the oldest purchase or open checkout in the window stops counting; ``None`` when nothing counts."""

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
        return _money(min(self.per_purchase_max, self.window_remaining).to_integral_value(rounding=ROUND_FLOOR))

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
        override_applies = self.override is not None and self.override.applies(now)
        return {
            "automatic_tier": self.automatic_tier,
            "settled_credits": f"{self.settled:.2f}",
            "held_by_dispute": self.held_by_dispute,
            "held_by_fraud_warning": self.held_by_fraud_warning,
            "override": self.override.view(now) if self.override is not None else None,
            "source": "override" if override_applies else "automatic",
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
        return f"Your organization can add up to {dollars(self.max_purchase)} more for now."


def _amount(value: Decimal | None) -> str | None:
    return f"{value:.2f}" if value is not None else None


def dollars(value: Decimal) -> str:
    """``$40`` for whole dollars, ``$12.50`` otherwise."""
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


async def _holds(db: AsyncSession, settings: BillingSettings, org_id: uuid.UUID) -> tuple[bool, bool]:
    """Whether a purchase is still disputed, and whether any purchase has had an early fraud warning."""
    disputed, warned = (
        await db.execute(
            select(
                func.max(case((NrStripePayment.disputed.is_(True), 1), else_=0)),
                func.max(NrStripePayment.early_fraud_warning_at),
            ).where(NrStripePayment.org_id == org_id, NrStripePayment.livemode == settings.stripe_livemode)
        )
    ).one()
    return bool(disputed), warned is not None


async def purchase_limit(db: AsyncSession, settings: BillingSettings, org: NrOrg, now: datetime) -> PurchaseLimit:
    """``org``'s limits at ``now``. Under ``lock_checkouts`` on PostgreSQL the window count is exact."""
    tiers = settings.purchase_tiers
    settled = await settled_credits(db, settings, org.id, now)
    disputed, warned = await _holds(db, settings, org.id)
    tier_index = automatic_tier(tiers, settled, held=disputed or warned)
    per_purchase, window = tiers[tier_index].per_purchase, tiers[tier_index].window
    override = override_of(org)
    if override is not None and override.applies(now):
        if override.tier is not None:
            # A tier the ladder no longer has is read as its top tier.
            chosen = tiers[min(override.tier, len(tiers) - 1)]
            per_purchase, window = chosen.per_purchase, chosen.window
        elif override.per_purchase is not None and override.window is not None:
            per_purchase, window = override.per_purchase, override.window
    # The deployment's ceiling applies to every organization, an override included. A tier above it
    # is read as the ceiling: NORTHROUTER_STRIPE_MAX_PURCHASE_CAD is at most the max grant.
    per_purchase = min(per_purchase, settings.purchase_max)

    window_start = now - timedelta(days=settings.purchase_window_days)
    purchases = (
        await db.execute(
            select(NrStripePayment.credits_granted, NrStripePayment.created_at).where(
                NrStripePayment.org_id == org.id,
                NrStripePayment.livemode == settings.stripe_livemode,
                NrStripePayment.created_at > window_start,
            )
        )
    ).all()
    checkouts = (
        await db.execute(
            select(NrStripeCheckout.credits, NrStripeCheckout.expires_at).where(
                NrStripeCheckout.org_id == org.id,
                NrStripeCheckout.livemode == settings.stripe_livemode,
                NrStripeCheckout.fulfilled_at.is_(None),
                NrStripeCheckout.expires_at > now,
            )
        )
    ).all()
    frees = [_utc(created) + timedelta(days=settings.purchase_window_days) for _credits, created in purchases]
    frees += [_utc(expires) for _credits, expires in checkouts]
    return PurchaseLimit(
        automatic_tier=tier_index,
        settled=settled,
        held_by_dispute=disputed,
        held_by_fraud_warning=warned,
        override=override,
        per_purchase_max=_money(per_purchase),
        window_max=_money(window),
        window_days=settings.purchase_window_days,
        purchased_in_window=_money(sum((_money(credits) for credits, _created in purchases), _ZERO)),
        open_checkouts=_money(sum((_money(credits) for credits, _expires in checkouts), _ZERO)),
        room_frees_at=min(frees) if frees else None,
    )
