"""Operator routes for purchase limits: read an organization's limits, and set or remove an override.

They take the billing service token or the master key, like ``PUT /orgs/{id}/purchases``,
which stays the on/off switch. An override replaces the automatic tier until it expires or
is removed, so an operator can raise a limit (a known customer on day one) or lower it
(pin at the first tier). Every change is recorded in ``nr_purchase_limit_events``.
"""

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.api.deps import get_db
from gateway.exceptions.organizations_exceptions import OrganizationNotFoundError
from gateway.services.tenancy import OrganizationService
from northrouter_billing.adapter import NorthRouterBillingAdapter, lock_org
from northrouter_billing.models import MONEY_MAX, NrOrg, NrPurchaseLimitEvent, _money
from northrouter_billing.purchase_limits import purchase_limit
from northrouter_billing.routes import SettingsDep, require_billing_service
from northrouter_billing.settings import BillingSettings

purchase_limit_router = APIRouter(prefix="/nr/billing", tags=["NorthRouter billing"])
logger = logging.getLogger(__name__)

HISTORY_LIMIT = 50


class PurchaseLimitOverrideRequest(BaseModel):
    """An override: either ``tier``, or both ``per_purchase_max`` and ``window_max``, in credits (CAD)."""

    model_config = ConfigDict(extra="forbid")

    tier: int | None = Field(default=None, ge=0, description="A tier of the configured ladder, 0 being the first.")
    per_purchase_max: str | None = Field(default=None, min_length=1, max_length=32)
    window_max: str | None = Field(default=None, min_length=1, max_length=32)
    expires_at: AwareDatetime | None = Field(default=None, description="When the override stops; omit for never.")
    reason: str = Field(min_length=1, max_length=500, description="Kept for audit; never shown to the customer.")


class PurchaseLimitRemoveRequest(BaseModel):
    """Why the override is removed, kept for audit."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


def _whole_dollars(raw: str, name: str) -> Decimal:
    try:
        amount = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise HTTPException(status_code=422, detail=f"{name} must be a whole number of credits") from exc
    # Purchases are whole numbers of credits, so a limit with cents could never be bought up to.
    if not amount.is_finite() or amount != amount.to_integral_value() or amount > MONEY_MAX:
        raise HTTPException(status_code=422, detail=f"{name} must be a whole number of credits")
    return _money(amount)


def _checked_override(
    body: PurchaseLimitOverrideRequest, settings: BillingSettings, now: datetime
) -> tuple[int | None, Decimal | None, Decimal | None]:
    """The override's tier or amounts, refused with ``422`` unless they make a usable limit."""
    explicit = (body.per_purchase_max, body.window_max)
    if body.tier is not None:
        if any(value is not None for value in explicit):
            raise HTTPException(status_code=422, detail="Give either tier or per_purchase_max and window_max, not both")
        if body.tier >= len(settings.purchase_tiers):
            raise HTTPException(
                status_code=422, detail=f"tier must be between 0 and {len(settings.purchase_tiers) - 1}"
            )
    elif body.per_purchase_max is None or body.window_max is None:
        raise HTTPException(status_code=422, detail="Give either tier or both per_purchase_max and window_max")
    if body.expires_at is not None and body.expires_at <= now:
        raise HTTPException(status_code=422, detail="expires_at must be in the future")
    if body.tier is not None:
        return body.tier, None, None
    assert body.per_purchase_max is not None and body.window_max is not None
    per_purchase = _whole_dollars(body.per_purchase_max, "per_purchase_max")
    window = _whole_dollars(body.window_max, "window_max")
    # NORTHROUTER_STRIPE_MAX_PURCHASE_CAD is the ceiling for every organization, so more would never apply.
    if not settings.purchase_min <= per_purchase <= settings.purchase_max:
        raise HTTPException(
            status_code=422,
            detail=f"per_purchase_max must be between {settings.purchase_min:.2f} and {settings.purchase_max:.2f}",
        )
    if window < per_purchase:
        raise HTTPException(status_code=422, detail="window_max must not be below per_purchase_max")
    return None, per_purchase, window


def _reason(raw: str) -> str:
    reason = raw.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="reason must not be blank")
    return reason


def _event_view(event: NrPurchaseLimitEvent) -> dict[str, Any]:
    expires_at = event.expires_at
    created_at = event.created_at
    return {
        "action": event.action,
        "tier": event.tier,
        "per_purchase_max": f"{_money(event.per_purchase):.2f}" if event.per_purchase is not None else None,
        "window_max": f"{_money(event.window):.2f}" if event.window is not None else None,
        "expires_at": _iso(expires_at),
        "reason": event.reason,
        "principal": event.principal,
        "created_at": _iso(created_at),
    }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)).isoformat()


async def _view(db: AsyncSession, settings: BillingSettings, org: NrOrg, organization_id: uuid.UUID) -> dict[str, Any]:
    now = datetime.now(UTC)
    limit = await purchase_limit(db, settings, org, now)
    history = (
        await db.scalars(
            select(NrPurchaseLimitEvent)
            .where(NrPurchaseLimitEvent.org_id == org.id)
            .order_by(NrPurchaseLimitEvent.created_at.desc(), NrPurchaseLimitEvent.id.desc())
            .limit(HISTORY_LIMIT)
        )
    ).all()
    return {
        "organization_id": str(organization_id),
        "purchases_allowed": org.purchases_allowed,
        **limit.operator_view(now, settings.purchase_min),
        "settle_days": settings.purchase_settle_days,
        # The configured ladder, so an operator surface can offer the valid
        # tiers instead of guessing a range. Read-only display data: the write
        # path re-validates the tier against the same settings either way.
        "tiers": [
            {
                "tier": index,
                "settled": f"{tier.settled:.2f}",
                "per_purchase": f"{tier.per_purchase:.2f}",
                "window": f"{tier.window:.2f}",
            }
            for index, tier in enumerate(settings.purchase_tiers)
        ],
        "history": [_event_view(event) for event in history],
    }


async def _locked_org(db: AsyncSession, settings: BillingSettings, organization_id: uuid.UUID) -> NrOrg:
    """The organization's billing row, created if needed, under its row lock until the transaction ends.

    Override changes to one organization then run one at a time, so the row and the newest entry in
    ``nr_purchase_limit_events`` always agree.
    """
    org = await NorthRouterBillingAdapter(db, settings).ensure_org(organization_id)
    await lock_org(db, org.id)
    await db.refresh(org)
    return org


@purchase_limit_router.get("/orgs/{organization_id}/purchase-limits")
async def get_purchase_limits(
    organization_id: uuid.UUID,
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """The organization's automatic tier and why, any override, the limits in force, the window, and the history.

    Creates no ``NrOrg`` row, like the other billing reads: an organization never billed is shown
    as a new one would be.
    """
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == organization_id))
    if org is None:
        if not await OrganizationService(db, membership_listener=None).has_organization(organization_id):
            raise OrganizationNotFoundError(organization_id)
        # Not added to the session, so nothing is written. An organization with no billing row
        # is refused at checkout (fail-closed), so the placeholder reports purchases off.
        org = NrOrg(
            id=uuid.uuid4(), otari_org_id=organization_id, status="active", balance=_money(0), purchases_allowed=False
        )
    return await _view(db, settings, org, organization_id)


@purchase_limit_router.put("/orgs/{organization_id}/purchase-limits")
async def set_purchase_limit_override(
    organization_id: uuid.UUID,
    body: PurchaseLimitOverrideRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Replace the automatic tier with a tier or explicit amounts, until ``expires_at`` or removal."""
    reason = _reason(body.reason)
    tier, per_purchase, window = _checked_override(body, settings, datetime.now(UTC))
    expires_at = body.expires_at.astimezone(UTC) if body.expires_at is not None else None
    org = await _locked_org(db, settings, organization_id)
    # Taken under the lock, so the newest event is always the change that is stored on the row.
    now = datetime.now(UTC)
    org.purchase_limit_tier = tier
    org.purchase_limit_per_purchase = per_purchase
    org.purchase_limit_window = window
    org.purchase_limit_expires_at = expires_at
    db.add(
        NrPurchaseLimitEvent(
            org_id=org.id,
            action="set",
            tier=tier,
            per_purchase=per_purchase,
            window=window,
            expires_at=expires_at,
            reason=reason,
            principal=principal,
            created_at=now,
        )
    )
    await db.flush()
    view = await _view(db, settings, org, organization_id)
    await db.commit()
    logger.info(
        "Purchase limit override for organization %s set by %s: %s, until %s",
        organization_id,
        principal,
        f"tier {tier}" if tier is not None else f"{per_purchase} per purchase, {window} per window",
        expires_at.isoformat() if expires_at is not None else "it is removed",
    )
    return view


@purchase_limit_router.delete("/orgs/{organization_id}/purchase-limits")
async def remove_purchase_limit_override(
    organization_id: uuid.UUID,
    body: PurchaseLimitRemoveRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Remove the override, so the automatic tier applies again. With no override, nothing changes or is recorded."""
    reason = _reason(body.reason)
    org = await _locked_org(db, settings, organization_id)
    had_override = org.purchase_limit_tier is not None or org.purchase_limit_per_purchase is not None
    org.purchase_limit_tier = None
    org.purchase_limit_per_purchase = None
    org.purchase_limit_window = None
    org.purchase_limit_expires_at = None
    if had_override:
        db.add(
            NrPurchaseLimitEvent(
                org_id=org.id, action="removed", reason=reason, principal=principal, created_at=datetime.now(UTC)
            )
        )
    await db.flush()
    view = await _view(db, settings, org, organization_id)
    await db.commit()
    logger.info(
        "Purchase limit override for organization %s %s by %s",
        organization_id,
        "removed" if had_override else "was already absent; nothing removed",
        principal,
    )
    return view
