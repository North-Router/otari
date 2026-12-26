"""Billing service, customer read, and hold-maintenance routes."""

import base64
import binascii
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from gateway.api.deps import (
    get_config,
    get_current_identity,
    get_db,
    verify_api_key_or_master_key,
    verify_master_key,
)
from gateway.api.key_scopes import key_scope
from gateway.core.config import GatewayConfig
from gateway.exceptions.organizations_exceptions import NotAuthorizedError, OrganizationNotFoundError
from gateway.models.api_keys import APIKey
from gateway.models.tenancy import MANAGEMENT_ROLES
from gateway.models.tenancy import User as TenancyUser
from gateway.services.tenancy import OrganizationService
from northrouter_billing.adapter import (
    NorthRouterBillingAdapter,
    expired_condition,
    held_amount,
    lock_org,
    post_ledger,
    unexpired_lot_condition,
)
from northrouter_billing.grants import GrantRejected, _aware, _utc, apply_grant, apply_status, key_digest
from northrouter_billing.models import (
    NrCreditLot,
    NrHold,
    NrLedgerEntry,
    NrModelRule,
    NrOrg,
    _money,
)
from northrouter_billing.notifications import threshold_for
from northrouter_billing.settings import CREDIT_CURRENCY, MASTER, BillingSettings, current_settings

billing_router = APIRouter(prefix="/nr/billing", tags=["NorthRouter billing"])
logger = logging.getLogger(__name__)

_DECIMAL_AMOUNT = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_INVALID_AMOUNT = "amount must be a finite non-zero decimal amount of credits (CAD)"
# How far ahead of this server's clock a status decision may claim to take effect.
_STATUS_CLOCK_SKEW = timedelta(minutes=5)
SWEEP_BATCH = 500
_HIDDEN_LEDGER_TYPES = ("hold", "release")
# Ledger entries that move credits in or out other than by spending them.
FUNDING_TYPES = ("grant", "refund", "expire")

SettingsDep = Annotated[BillingSettings, Depends(current_settings)]


class GrantRequest(BaseModel):
    """A signed grant or reversal in credits (CAD) and its stable idempotency key."""

    model_config = ConfigDict(extra="forbid")

    amount: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=500, description="Shown to the organization in its ledger.")
    source_ref: str | None = Field(
        default=None, max_length=255, description="The billing service's own reference, such as a payment id."
    )
    scope: str = Field(default="general", pattern=r"^[a-z][a-z0-9_]{0,63}$")
    expires_at: AwareDatetime | None = None


class ModelRuleRequest(BaseModel):
    """One model on one provider instance: its category, and the free-credit scope that pays for it, if any."""

    model_config = ConfigDict(extra="forbid")

    provider: str = Field(
        min_length=1, max_length=128, description="The provider instance name, as `instance:model` selectors use it."
    )
    model: str = Field(min_length=1, max_length=255, description="The exact model id on that provider.")
    category: Literal["text", "vision", "embedding", "audio", "other"]
    free_tier_scope: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")


class ExpireLotRequest(BaseModel):
    """Why a credit lot is being written off, kept for audit and never shown to the organization."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class StatusRequest(BaseModel):
    """An organization status decision from the billing service."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "suspended"]
    reason: str = Field(min_length=1, max_length=255)
    effective_at: AwareDatetime = Field(
        description="When the billing service made the decision. A decision older than the current one is ignored."
    )


class PurchaseAccessRequest(BaseModel):
    """Whether an organization's owners and admins may buy credits."""

    model_config = ConfigDict(extra="forbid")

    allowed: bool


def _person_uuid(user_id: str | None) -> uuid.UUID | None:
    if user_id is None:
        return None
    try:
        person = uuid.UUID(user_id)
    except ValueError:
        return None
    return person if str(person) == user_id else None


def _bearer(request: Request) -> str | None:
    scheme, separator, token = request.headers.get("Authorization", "").partition(" ")
    token = token.strip()
    return token if separator and scheme == "Bearer" and token else None


def _service_principal(request: Request, settings: BillingSettings) -> str | None:
    """The principal a billing service token authenticates as, or ``None`` when no token matches."""
    presented = _bearer(request)
    if presented is None:
        return None
    matched: str | None = None
    for principal, token in settings.service_tokens:
        # Compare against every token, so the time taken does not say which one matched.
        if secrets.compare_digest(presented.encode(), token.encode()) and matched is None:
            matched = principal
    return matched


async def require_billing_service(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
) -> str:
    """Accept the billing service token, or Otari's master key in a header (never a dashboard session).

    Returns the principal: ``service``, ``service_previous`` or ``master``.
    """
    principal = _service_principal(request, settings)
    if principal is not None:
        return principal
    await verify_master_key(request, db, config, None)
    return MASTER


async def _resolve_oauth_billing_caller(
    api_key: APIKey | None,
    organizations: OrganizationService,
    settings: BillingSettings,
) -> tuple[TenancyUser, uuid.UUID | None]:
    """Verify that an API key was issued to the billing OAuth app for an active user.

    Trusts ``api_keys.oauth_client_id``, which only the app grant exchange
    writes, never ``metadata``, which the key's owner can edit.
    """
    if api_key is None or not api_key.self_service or settings.oauth_client_id is None:
        raise NotAuthorizedError
    if api_key.oauth_client_id != settings.oauth_client_id:
        raise NotAuthorizedError
    person_id = _person_uuid(api_key.user_id)
    if person_id is None:
        raise NotAuthorizedError
    user = await organizations.users.get(person_id)
    if user is None or not user.is_active:
        raise NotAuthorizedError
    key_org_id = await organizations.get_organization_id_for_workspace(api_key.workspace_id)
    return user, key_org_id


async def require_billing_manager(
    organization_id: uuid.UUID,
    auth: tuple[APIKey | None, bool],
    db: AsyncSession,
    settings: BillingSettings,
) -> uuid.UUID:
    """Authorize an organization owner/admin (via a billing OAuth app key) or the master key.

    Creates no ``NrOrg`` row, so unauthorized requests and reads leave no state behind.
    """
    organizations = OrganizationService(db, membership_listener=None)
    api_key, is_master = auth
    if is_master:
        if not await organizations.has_organization(organization_id):
            raise OrganizationNotFoundError(organization_id)
        return organization_id

    user, key_org_id = await _resolve_oauth_billing_caller(api_key, organizations, settings)
    if key_org_id != organization_id or not await organizations.user_has_active_membership(
        organization_id=organization_id, user_id=user.id
    ):
        raise OrganizationNotFoundError(organization_id)
    organization = await organizations.organizations.get(organization_id)
    if organization is None:
        raise OrganizationNotFoundError(organization_id)
    await organizations.require_active_organization_management_access(user=user, organization=organization)
    return organization_id


@dataclass(frozen=True)
class BillingReader:
    """Who is reading an organization's billing, and whether they see the service's internal fields."""

    organization_id: uuid.UUID
    internal: bool


async def require_billing_reader(
    organization_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    config: Annotated[GatewayConfig, Depends(get_config)],
    settings: SettingsDep,
) -> BillingReader:
    """Accept the billing service token, the master key, or an organization owner/admin's billing app key."""
    if _service_principal(request, settings) is not None:
        if not await OrganizationService(db, membership_listener=None).has_organization(organization_id):
            raise OrganizationNotFoundError(organization_id)
        return BillingReader(organization_id=organization_id, internal=True)
    auth = await verify_api_key_or_master_key(request, db, config)
    await require_billing_manager(organization_id, auth, db, settings)
    return BillingReader(organization_id=organization_id, internal=auth[1])


def _parse_amount(raw: str, settings: BillingSettings) -> Decimal:
    raw_amount = raw.strip()
    if not _DECIMAL_AMOUNT.fullmatch(raw_amount):
        raise HTTPException(status_code=422, detail=_INVALID_AMOUNT)
    try:
        amount = _money(Decimal(raw_amount))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=_INVALID_AMOUNT) from exc
    if amount == 0:
        raise HTTPException(status_code=422, detail=_INVALID_AMOUNT)
    if abs(amount) > settings.max_grant:
        raise HTTPException(status_code=422, detail=f"amount must be at most {settings.max_grant} credits either way")
    return amount


@billing_router.post("/orgs/{organization_id}/grants")
async def grant_funds(
    organization_id: uuid.UUID,
    body: GrantRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Apply one signed credit or reversal, replay-safe by idempotency key."""
    amount = _parse_amount(body.amount, settings)
    try:
        result = await apply_grant(
            db,
            organization_id=organization_id,
            amount=amount,
            idempotency_key=body.idempotency_key,
            reason=body.reason,
            principal=principal,
            settings=settings,
            source_ref=body.source_ref,
            scope=body.scope,
            expires_at=body.expires_at,
        )
    except GrantRejected as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    ledger_type = result.pop("ledger_type", None)
    if ledger_type is None:
        return result
    await db.commit()
    logger.info(
        "Billing %s of %s credits applied to organization %s by %s (key %s)",
        ledger_type,
        amount,
        organization_id,
        principal,
        key_digest(body.idempotency_key),
    )
    return result


def _rule_view(rule: NrModelRule) -> dict[str, str | None]:
    return {
        "provider": rule.provider,
        "model": rule.model,
        "category": rule.category,
        "free_tier_scope": rule.free_tier_scope,
    }


@billing_router.get("/free-tier/models")
async def list_model_rules(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, list[dict[str, str | None]]]:
    """Every model rule, ordered by provider instance and model."""
    rules = await db.scalars(select(NrModelRule).order_by(NrModelRule.provider, NrModelRule.model))
    return {"data": [_rule_view(rule) for rule in rules]}


@billing_router.put("/free-tier/models")
async def upsert_model_rule(
    body: ModelRuleRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, str | None]:
    """Create or replace one model's category and free-tier eligibility on one provider instance."""
    provider = body.provider.strip()
    model = body.model.strip()
    if not provider or not model:
        raise HTTPException(status_code=422, detail="provider and model must not be blank")
    values = {
        "id": uuid.uuid4(),
        "provider": provider,
        "model": model,
        "category": body.category,
        "free_tier_scope": body.free_tier_scope,
    }
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        sqlite_statement = (
            sqlite_insert(NrModelRule)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["provider", "model"],
                set_={"category": body.category, "free_tier_scope": body.free_tier_scope},
            )
        )
        await db.execute(sqlite_statement)
    elif dialect == "postgresql":
        postgres_statement = (
            pg_insert(NrModelRule)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["provider", "model"],
                set_={"category": body.category, "free_tier_scope": body.free_tier_scope},
            )
        )
        await db.execute(postgres_statement)
    else:
        rule = await db.scalar(select(NrModelRule).where(NrModelRule.provider == provider, NrModelRule.model == model))
        if rule is None:
            db.add(NrModelRule(**values))
        else:
            rule.category = body.category
            rule.free_tier_scope = body.free_tier_scope
    await db.flush()
    rule = await db.scalar(
        select(NrModelRule)
        .where(NrModelRule.provider == provider, NrModelRule.model == model)
        .execution_options(populate_existing=True)
    )
    if rule is None:
        raise RuntimeError("Model rule upsert did not produce a row")
    result = _rule_view(rule)
    await db.commit()
    return result


@billing_router.delete("/free-tier/models")
async def delete_model_rule(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
    provider: Annotated[str, Query(min_length=1, max_length=128)],
    model: Annotated[str, Query(min_length=1, max_length=255)],
) -> dict[str, bool]:
    """Delete the rule for one model on one provider instance."""
    rule = await db.scalar(select(NrModelRule).where(NrModelRule.provider == provider, NrModelRule.model == model))
    if rule is None:
        raise HTTPException(status_code=404, detail="model rule not found")
    await db.delete(rule)
    await db.commit()
    return {"deleted": True}


@billing_router.post("/orgs/{organization_id}/lots/{lot_id}/expire")
async def expire_lot(
    organization_id: uuid.UUID,
    lot_id: uuid.UUID,
    body: ExpireLotRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, Any]:
    """Write off a credit lot's remaining balance, to claw back a mistaken or abused grant.

    The write-off lands as a scoped ``expire`` ledger entry (one per lot) recording
    the reason and the principal, so scoped grants minus scoped spending still
    reconcile. Calling it again on a written-off lot writes nothing new.
    """
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="reason must not be blank")
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == organization_id))
    if org is None:
        raise OrganizationNotFoundError(organization_id)
    await lock_org(db, org.id)
    lot = await db.get(NrCreditLot, lot_id, populate_existing=True)
    if lot is None or lot.org_id != org.id:
        raise HTTPException(status_code=404, detail="credit lot not found")
    written_off = _money(lot.remaining)
    if written_off > 0:
        lot.remaining = _money(0)
        await post_ledger(
            db,
            org_id=org.id,
            entry_type="expire",
            amount=written_off,
            ref=f"expire:{lot.id}",
            description="Free credit expired or clawed back",
            metadata_json=json.dumps(
                {"lot_id": str(lot.id), "principal": principal, "reason": reason},
                sort_keys=True,
                separators=(",", ":"),
            ),
            scope=lot.scope,
        )
    await db.commit()
    if written_off > 0:
        logger.info(
            "Billing write-off of %s credits from lot %s of organization %s by %s",
            written_off,
            lot_id,
            organization_id,
            principal,
        )
    return {
        "lot_id": str(lot.id),
        "scope": lot.scope,
        "written_off": str(written_off),
        "remaining": str(_money(lot.remaining)),
    }


@billing_router.post("/orgs/{organization_id}/status")
async def set_organization_status(
    organization_id: uuid.UUID,
    body: StatusRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Apply a status decision unless a newer one is already in force, and record it either way."""
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(status_code=422, detail="reason must not be blank")
    effective_at = body.effective_at.astimezone(UTC)
    if effective_at > datetime.now(UTC) + _STATUS_CLOCK_SKEW:
        raise HTTPException(status_code=422, detail="effective_at must not be in the future")

    org = await NorthRouterBillingAdapter(db, settings).ensure_org(organization_id)
    applied, from_status = await apply_status(
        db, org, status=body.status, reason=reason, effective_at=effective_at, principal=principal
    )
    status = org.status
    in_force_since = _aware(org.status_effective_at)
    await db.commit()
    logger.info(
        "Billing status %s for organization %s by %s: %s -> %s (%s)",
        "applied" if applied else "ignored as stale",
        organization_id,
        principal,
        from_status,
        body.status,
        effective_at.isoformat(),
    )
    return {
        "status": status,
        "applied": applied,
        "effective_at": in_force_since.isoformat() if in_force_since is not None else None,
    }


@billing_router.put("/orgs/{organization_id}/purchases")
async def set_purchase_access(
    organization_id: uuid.UUID,
    body: PurchaseAccessRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
    principal: Annotated[str, Depends(require_billing_service)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """Allow or stop credit purchases for one organization.

    Purchases are open for every organization since nr_0016; this route stops one and
    starts it again. Stopping them refuses new checkouts only: a checkout already
    started is still credited when it is paid.
    """
    org = await NorthRouterBillingAdapter(db, settings).ensure_org(organization_id)
    was_allowed = org.purchases_allowed
    org.purchases_allowed = body.allowed
    await db.commit()
    logger.info(
        "Credit purchases for organization %s set to %s by %s (were %s)",
        organization_id,
        "allowed" if body.allowed else "not allowed",
        principal,
        "allowed" if was_allowed else "not allowed",
    )
    return {"organization_id": str(organization_id), "purchases_allowed": body.allowed}


@billing_router.get("/context", openapi_extra=key_scope(None))
async def get_billing_context(
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Annotated[tuple[APIKey | None, bool], Depends(verify_api_key_or_master_key)],
    settings: SettingsDep,
) -> dict[str, str | None]:
    """Return the caller's organization ID and role for the NorthRouter billing site."""
    organizations = OrganizationService(db, membership_listener=None)
    api_key, is_master = auth
    if is_master:
        bootstrap_id = await organizations.bootstrap_operator_id()
        bootstrap_user = await organizations.users.get(bootstrap_id) if bootstrap_id is not None else None
        if bootstrap_user is not None:
            try:
                active_org = await organizations.get_active_organization_for_user(bootstrap_user)
            except NotAuthorizedError:
                active_org = None
            if active_org is not None:
                membership = await organizations.members.get_active_by_organization_and_user(
                    active_org.id, bootstrap_user.id
                )
                role = membership.role if membership is not None else "operator"
                return {"organization_id": str(active_org.id), "role": role}
        return {"organization_id": None, "role": "operator"}

    user, key_org_id = await _resolve_oauth_billing_caller(api_key, organizations, settings)
    if key_org_id is None:
        raise NotAuthorizedError
    membership = await organizations.members.get_active_by_organization_and_user(key_org_id, user.id)
    if membership is None:
        raise OrganizationNotFoundError(key_org_id)
    return {"organization_id": str(key_org_id), "role": membership.role}


@billing_router.post("/holds/sweep")
async def sweep_holds(
    db: Annotated[AsyncSession, Depends(get_db)],
    _principal: Annotated[str, Depends(require_billing_service)],
) -> dict[str, Any]:
    """Release up to ``SWEEP_BATCH`` expired open holds; ``more`` says whether to call again."""
    now = datetime.now(UTC)
    holds = list(
        await db.scalars(
            select(NrHold)
            .where(and_(NrHold.state == "open", expired_condition(now)))
            .order_by(NrHold.expires_at, NrHold.id)
            .limit(SWEEP_BATCH)
            .with_for_update(skip_locked=True)
        )
    )
    for hold in holds:
        hold.state = "released"
        hold.released_at = now
        await post_ledger(db, org_id=hold.org_id, entry_type="release", amount=hold.amount, ref=f"release:{hold.id}")
    await db.commit()
    return {"released": len(holds), "more": len(holds) == SWEEP_BATCH}


@billing_router.get("/me/account")
async def get_my_account(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """The caller's active organization's billing status and funds, for the dashboard top bar.

    An organization that has never been granted or charged anything has no ``NrOrg`` row yet:
    it reads as an active account with nothing in it, as ``get_account`` does, and the read
    creates no row.
    """
    organizations = OrganizationService(db, membership_listener=None)
    active_org = await organizations.get_active_organization_for_user(identity)
    membership = await organizations.members.get_active_by_organization_and_user(active_org.id, identity.id)
    if membership is None or membership.role not in MANAGEMENT_ROLES:
        raise NotAuthorizedError
    settings = current_settings()
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == active_org.id))
    balance = _money(org.balance) if org is not None else _money(0)
    held = await held_amount(db, org.id, datetime.now(UTC)) if org is not None else _money(0)
    account: dict[str, Any] = {
        "organization_id": str(active_org.id),
        "status": org.status if org is not None else "active",
        "balance": str(balance),
        "held": str(held),
        "available": str(_money(balance - held)),
        "currency": CREDIT_CURRENCY,
        # For the dashboard's low-balance banner: the same line the low-balance mail uses.
        "low_balance_threshold": str(
            threshold_for(org, settings) if org is not None else _money(settings.low_balance_default)
        ),
    }
    if org is None:
        return account
    credit = await _free_credit(db, org.id, datetime.now(UTC))
    if _money(credit["balance"]) > 0:
        account["free_credit"] = {
            "balance": credit["balance"],
            "nearest_expiry": credit["nearest_expiry"],
            "nearest_expiry_amount": credit["nearest_expiry_amount"],
        }
    return account


@billing_router.get("/me/free-credit")
async def get_my_free_credit(
    identity: Annotated[TenancyUser, Depends(get_current_identity)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Return the member-visible organization free-credit read for the NorthRouter dashboard."""
    organizations = OrganizationService(db, membership_listener=None)
    active_org = await organizations.get_active_organization_for_user(identity)
    membership = await organizations.members.get_active_by_organization_and_user(active_org.id, identity.id)
    if membership is None:
        raise NotAuthorizedError
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == active_org.id))
    if org is None:
        raise OrganizationNotFoundError(active_org.id)
    credit = await _free_credit(db, org.id, datetime.now(UTC))
    return {
        "balance": credit["balance"],
        "nearest_expiry": credit["nearest_expiry"],
        "nearest_expiry_amount": credit["nearest_expiry_amount"],
    }


async def _free_credit(db: AsyncSession, org_id: uuid.UUID, now: datetime) -> dict[str, Any]:
    """Return the unexpired positive lots and their customer-safe aggregate."""
    lots = list(
        await db.scalars(
            select(NrCreditLot)
            .where(
                NrCreditLot.org_id == org_id,
                NrCreditLot.remaining > 0,
                unexpired_lot_condition(now),
            )
            .order_by(
                NrCreditLot.expires_at.is_(None),
                NrCreditLot.expires_at,
                NrCreditLot.created_at,
                NrCreditLot.id,
            )
        )
    )
    balance = _money(sum((_money(lot.remaining) for lot in lots), _money(0)))
    expiries = [_utc(lot.expires_at) for lot in lots if lot.expires_at is not None]
    nearest = min(expiries, default=None)
    expiring = _money(
        sum(
            (_money(lot.remaining) for lot in lots if lot.expires_at is not None and _utc(lot.expires_at) == nearest),
            _money(0),
        )
    )
    return {
        "balance": str(balance),
        "nearest_expiry": nearest.isoformat() if nearest is not None else None,
        "nearest_expiry_amount": str(expiring) if nearest is not None else None,
        "lots": [
            {
                "id": str(lot.id),
                "scope": lot.scope,
                "amount": str(_money(lot.amount)),
                "remaining": str(_money(lot.remaining)),
                "expires_at": _utc(lot.expires_at).isoformat() if lot.expires_at is not None else None,
                "source_ref": lot.source_ref,
            }
            for lot in lots
        ],
    }


def _categories_used(org: NrOrg | None) -> list[str]:
    """Decode the organization's deduplicated model category evidence."""
    if org is None:
        return []
    try:
        value = json.loads(org.categories_used)
    except (TypeError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) and all(isinstance(item, str) for item in value) else []


@billing_router.get("/orgs/{organization_id}/account", openapi_extra=key_scope(None))
async def get_account(
    reader: Annotated[BillingReader, Depends(require_billing_reader)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: SettingsDep,
) -> dict[str, Any]:
    """An organization's billing status and funds, as the request gates judge them."""
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == reader.organization_id))
    balance = _money(org.balance) if org is not None else _money(0)
    held = await held_amount(db, org.id, datetime.now(UTC)) if org is not None else _money(0)
    account: dict[str, Any] = {
        "organization_id": str(reader.organization_id),
        "status": org.status if org is not None else "active",
        "balance": str(balance),
        "held": str(held),
        "available": str(_money(balance - held)),
        "currency": CREDIT_CURRENCY,
        "min_available": str(settings.min_available),
        "concurrency_limit": settings.concurrency_limit,
    }
    if reader.internal:
        effective_at = _aware(org.status_effective_at) if org is not None else None
        account["suspend_reason"] = org.suspend_reason if org is not None else None
        account["status_effective_at"] = effective_at.isoformat() if effective_at is not None else None
        if org is not None:
            account["free_credit"] = await _free_credit(db, org.id, datetime.now(UTC))
        else:
            account["free_credit"] = {
                "balance": "0.000000",
                "nearest_expiry": None,
                "nearest_expiry_amount": None,
                "lots": [],
            }
        account["purchases_allowed"] = org.purchases_allowed if org is not None else False
        account["ever_used_paid_model"] = org.ever_paid_model_at is not None if org is not None else False
        account["categories_used"] = _categories_used(org)
    return account


def _encode_cursor(entry: NrLedgerEntry) -> str:
    raw = json.dumps([entry.created_at.isoformat(), str(entry.id)], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        created_at, entry_id = json.loads(raw)
        return datetime.fromisoformat(created_at), uuid.UUID(entry_id)
    except (binascii.Error, ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="cursor is not one this endpoint returned") from exc


@billing_router.get("/orgs/{organization_id}/ledger", openapi_extra=key_scope(None))
async def get_ledger(
    reader: Annotated[BillingReader, Depends(require_billing_reader)],
    db: Annotated[AsyncSession, Depends(get_db)],
    kind: Annotated[Literal["funding", "all"], Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> dict[str, Any]:
    """Read an organization's billing ledger, newest first, without hold/release noise.

    ``kind`` narrows the rows: ``funding`` is credits moved in or out other than by
    spending them (grants, refunds, expiries); ``all`` is everything except
    hold/release. The default is ``all``, not ``/me/ledger``'s ``funding``, because
    this route's machine callers read the full stream. The filter applies before
    pagination, so cursors stay exact. Pass ``next_cursor`` back as ``cursor`` for
    the next page. Internal references are shown only to the billing service and
    the master key.
    """
    org = await db.scalar(select(NrOrg).where(NrOrg.otari_org_id == reader.organization_id))
    if org is None:
        return {"data": [], "next_cursor": None}
    query = select(NrLedgerEntry).where(NrLedgerEntry.org_id == org.id)
    if kind == "funding":
        query = query.where(NrLedgerEntry.type.in_(FUNDING_TYPES))
    else:
        query = query.where(NrLedgerEntry.type.not_in(_HIDDEN_LEDGER_TYPES))
    if cursor is not None:
        after_created_at, after_id = _decode_cursor(cursor)
        query = query.where(
            or_(
                NrLedgerEntry.created_at < after_created_at,
                and_(NrLedgerEntry.created_at == after_created_at, NrLedgerEntry.id < after_id),
            )
        )
    entries = list(
        await db.scalars(query.order_by(NrLedgerEntry.created_at.desc(), NrLedgerEntry.id.desc()).limit(limit + 1))
    )
    page, more = entries[:limit], len(entries) > limit
    return {
        "data": [ledger_row(entry, internal=reader.internal) for entry in page],
        "next_cursor": _encode_cursor(page[-1]) if more and page else None,
    }


def ledger_row(entry: NrLedgerEntry, *, internal: bool) -> dict[str, Any]:
    """One ledger entry as a reader sees it; ``internal`` adds the service's own reference."""
    row: dict[str, Any] = {
        "id": str(entry.id),
        "type": entry.type,
        "amount": str(entry.amount),
        "currency": CREDIT_CURRENCY,
        "description": entry.description,
        "created_at": _utc(entry.created_at).isoformat(),
        # Free-credit grants leave the balance alone, and a charge drawn from
        # several lots spans several rows; scope is what explains both.
        "scope": entry.scope,
        # On a charge: what core priced it at, in which currency, and the rate applied.
        "source_amount": str(_money(entry.source_amount)) if entry.source_amount is not None else None,
        "source_currency": entry.source_currency,
        "fx_rate": str(entry.fx_rate) if entry.fx_rate is not None else None,
        "provider": entry.provider,
        "instance": entry.instance,
        "model": entry.model,
    }
    if internal:
        row["ref"] = entry.ref
    return row
