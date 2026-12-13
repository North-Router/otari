"""Notification routes: the caller's billing-mail choices, and the sweep cron sends mail with.

``/me/notifications`` is the Notifications section of the dashboard's Account
settings. Which mail a person gets is theirs to choose, for every organization
they manage; the low-balance threshold is the active organization's, and only
its owners and admins may change it.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.api.deps import get_config, get_current_identity, get_db
from gateway.core.config import GatewayConfig
from gateway.exceptions.organizations_exceptions import NotAuthorizedError
from gateway.models.tenancy import MANAGEMENT_ROLES
from gateway.models.tenancy import User as TenancyUser
from gateway.services.mail.mailer import Mailer
from gateway.services.tenancy import OrganizationService
from northrouter_billing import notifications
from northrouter_billing.adapter import NorthRouterBillingAdapter, insert_if_absent, lock_org
from northrouter_billing.credit_routes import _caller_org
from northrouter_billing.models import CUSTOMER_NOTIFICATION_KINDS, MONEY_MAX, NrNotificationOptOut, NrOrg, _money
from northrouter_billing.routes import SettingsDep, require_billing_service
from northrouter_billing.settings import BillingSettings

notification_router = APIRouter(prefix="/nr/billing", tags=["NorthRouter billing"])

_CENT = Decimal("0.01")


class NotificationSettingsUpdate(BaseModel):
    """What the caller changes. ``low_balance_threshold`` set to ``null`` returns it to the default."""

    model_config = ConfigDict(extra="forbid")

    email: dict[str, bool] | None = Field(
        default=None, description="Billing mail kinds the caller wants (true) or not (false)."
    )
    low_balance_threshold: str | None = Field(default=None, max_length=32)


def _parse_threshold(raw: str) -> Decimal:
    try:
        value = Decimal(raw.strip())
    except InvalidOperation as exc:
        raise HTTPException(status_code=422, detail="low_balance_threshold must be an amount of credits") from exc
    if not value.is_finite() or value != value.quantize(_CENT) or value < 0 or value > MONEY_MAX:
        raise HTTPException(status_code=422, detail="low_balance_threshold must be zero or more credits, to the cent")
    return _money(value)


async def _view(
    db: AsyncSession,
    identity: TenancyUser,
    otari_org_id: uuid.UUID,
    org: NrOrg | None,
    role: str,
    settings: BillingSettings,
    mailer: Mailer,
) -> dict[str, Any]:
    opted_out = set(
        await db.scalars(select(NrNotificationOptOut.kind).where(NrNotificationOptOut.user_id == identity.id))
    )
    organization = await OrganizationService(db, membership_listener=None).organizations.get(otari_org_id)
    manager = role in MANAGEMENT_ROLES
    threshold = notifications.threshold_for(org, settings) if org is not None else _money(settings.low_balance_default)
    return {
        "organization_id": str(otari_org_id),
        "organization_name": organization.name if organization is not None else None,
        # Billing mail goes to owners and admins with a verified address; this says whether the caller is one.
        "receives_billing_email": manager and identity.email_verified_at is not None,
        "role": role,
        "email_verified": identity.email_verified_at is not None,
        "mail_enabled": mailer.can_deliver_links,
        "email": {kind: kind not in opted_out for kind in CUSTOMER_NOTIFICATION_KINDS},
        "low_balance_threshold": str(threshold),
        "low_balance_threshold_default": str(_money(settings.low_balance_default)),
        "low_balance_threshold_is_default": org is None or org.low_balance_threshold is None,
        "can_edit_threshold": manager,
        "min_available": str(_money(settings.min_available)),
    }


@notification_router.get("/me/notifications")
async def get_my_notifications(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """The caller's billing-mail choices, and the active organization's low-balance threshold."""
    otari_org_id, org, role = await _caller_org(identity, db, manager=False)
    return await _view(db, identity, otari_org_id, org, role, settings, Mailer(config))


@notification_router.put("/me/notifications")
async def update_my_notifications(
    body: NotificationSettingsUpdate,
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Change which billing mail the caller gets, and (owners and admins) the organization's threshold.

    Mail choices are the caller's own and apply to every organization they
    manage. A threshold change re-arms the low-balance mail when the balance is
    above the new line, so lowering it never mails at once; the next charge
    that crosses it does.
    """
    otari_org_id, org, role = await _caller_org(identity, db, manager=False)
    if body.email is not None:
        unknown = set(body.email) - set(CUSTOMER_NOTIFICATION_KINDS)
        if unknown:
            raise HTTPException(status_code=422, detail=f"Unknown billing email: {', '.join(sorted(unknown))}")
        for kind, wanted in body.email.items():
            if wanted:
                await db.execute(
                    delete(NrNotificationOptOut).where(
                        NrNotificationOptOut.user_id == identity.id, NrNotificationOptOut.kind == kind
                    )
                )
            else:
                await insert_if_absent(
                    db,
                    NrNotificationOptOut,
                    {"user_id": identity.id, "kind": kind, "created_at": datetime.now(UTC)},
                    ["user_id", "kind"],
                )
    if "low_balance_threshold" in body.model_fields_set:
        if role not in MANAGEMENT_ROLES:
            raise NotAuthorizedError
        threshold = _parse_threshold(body.low_balance_threshold) if body.low_balance_threshold is not None else None
        org = await NorthRouterBillingAdapter(db, settings).ensure_org(otari_org_id)
        await lock_org(db, org.id)
        await db.refresh(org)
        org.low_balance_threshold = threshold
        if _money(org.balance) > notifications.threshold_for(org, settings):
            org.low_balance_armed = True
    await db.commit()
    if org is not None:
        await db.refresh(org)
    return await _view(db, identity, otari_org_id, org, role, settings, Mailer(config))


@notification_router.post("/notifications/sweep")
async def sweep_notifications(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Send pending billing mail. Run from cron every minute; ``more`` says a full batch was sent and more wait.

    Each mail is committed as it goes, so a crash part way never sends one twice.
    One that fails is tried again after a delay that starts at a minute and doubles,
    up to an hour, and is marked ``failed`` once it has gone undelivered for 72 hours.
    """
    return await notifications.sweep(db, Mailer(config), settings)
