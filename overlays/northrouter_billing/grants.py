"""Applying a grant or reversal, and a status decision: one code path for the service API and Stripe.

Neither function commits. The caller owns the transaction, so a Stripe event's
record, its payment row and the credit it grants commit together or not at all.
"""

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from northrouter_billing.adapter import NorthRouterBillingAdapter, insert_if_absent, lock_org, post_ledger
from northrouter_billing.models import NrCreditLot, NrGrantEvent, NrLedgerEntry, NrOrg, NrStatusEvent, _money
from northrouter_billing.settings import BillingSettings

# The shortest life a free-credit grant's explicit expiry may give its lot.
_MIN_LOT_LIFETIME = timedelta(hours=1)


class GrantRejected(Exception):
    """A grant that cannot be applied as asked; ``status_code`` is what the service API answers."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _utc(value: datetime) -> datetime:
    """``value`` as UTC; SQLite hands a timezone-aware column back without its zone."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _aware(value: datetime | None) -> datetime | None:
    return None if value is None else _utc(value)


def _one_year_after(value: datetime) -> datetime:
    """The same moment a calendar year later, with February 29 landing on February 28."""
    try:
        return value.replace(year=value.year + 1)
    except ValueError:
        return value.replace(year=value.year + 1, day=28)


# A free-credit grant's ledger ref: this, then its lot's id. One grant entry per lot.
LOT_GRANT_REF_PREFIX = "grant:lot:"


def grant_ledger_ref(idempotency_key: str) -> str:
    return f"grant:{hashlib.sha256(idempotency_key.encode()).hexdigest()}"


def key_digest(idempotency_key: str) -> str:
    """A short, non-reversible handle on an idempotency key, for logs."""
    return hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]


def grant_fingerprint(
    *,
    organization_id: uuid.UUID,
    amount: Decimal,
    reason: str,
    source_ref: str | None,
    scope: str = "general",
    expires_at: datetime | None = None,
) -> str:
    payload_values: dict[str, str | None] = {
        "amount": str(amount),
        "organization_id": str(organization_id),
        "reason": reason,
        "source_ref": source_ref,
    }
    if scope != "general":
        payload_values["expires_at"] = _utc(expires_at).isoformat() if expires_at is not None else None
        payload_values["scope"] = scope
    payload = json.dumps(
        payload_values,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _grant_result(event: NrGrantEvent, lot_id: uuid.UUID | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "granted": False,
        "replayed": True,
        "amount": str(event.amount),
        "ledger_entry_id": str(event.ledger_entry_id) if event.ledger_entry_id is not None else None,
        "balance_after": str(event.balance_after) if event.balance_after is not None else None,
    }
    if event.scope != "general":
        expiry = _aware(event.expires_at)
        result.update(
            {
                "scope": event.scope,
                "lot_id": str(lot_id) if lot_id is not None else None,
                "expires_at": expiry.isoformat() if expiry is not None else None,
            }
        )
    return result


async def _replayed_grant_result(db: AsyncSession, event: NrGrantEvent) -> dict[str, Any]:
    """Return a replay response only when a scoped grant's lot and ledger still exist."""
    if event.scope == "general":
        return _grant_result(event)
    lot = await db.scalar(
        select(NrCreditLot).where(
            NrCreditLot.org_id == event.org_id,
            NrCreditLot.source_ref == event.source_ref,
        )
    )
    if lot is None or event.ledger_entry_id is None or await db.get(NrLedgerEntry, event.ledger_entry_id) is None:
        raise GrantRejected(409, "scoped grant records are incomplete")
    return _grant_result(event, lot.id)


def _reject_fingerprint_mismatch(event: NrGrantEvent, fingerprint: str) -> None:
    if event.payload_fingerprint != fingerprint:
        raise GrantRejected(409, "idempotency_key was already used with a different payload")


async def apply_grant(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    amount: Decimal,
    idempotency_key: str,
    reason: str,
    principal: str,
    settings: BillingSettings,
    source_ref: str | None = None,
    scope: str = "general",
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Apply one signed credit or reversal in the caller's transaction, replay-safe by idempotency key.

    ``amount`` is already parsed and bounded by the caller. The result says
    whether money moved (``granted``) or a recorded grant was replayed.

    Raises:
        GrantRejected: the request is malformed, or its key or source reference
            was already used for something else.

    """
    if scope == "general" and expires_at is not None:
        raise GrantRejected(422, "expires_at is only valid for a scoped grant")
    if scope != "general" and amount < 0:
        raise GrantRejected(422, "scoped grants cannot be negative")
    if not idempotency_key.strip():
        raise GrantRejected(422, "idempotency_key must not be blank")
    reason = reason.strip()
    if not reason:
        raise GrantRejected(422, "reason must not be blank")
    source_ref = source_ref.strip() if source_ref is not None and source_ref.strip() else None

    existing = await db.get(NrGrantEvent, idempotency_key, populate_existing=True)
    # The fingerprint hashes the expiry as sent, never the defaulted one: an omitted
    # expires_at replays as omitted (409 against an explicit one), and concurrent
    # retries of one omitted-expiry grant cannot disagree on the fingerprint.
    intent_expiry = expires_at.astimezone(UTC) if expires_at is not None else None
    effective_expiry: datetime | None
    if scope != "general":
        effective_expiry = intent_expiry or (
            datetime.now(UTC) + timedelta(days=settings.free_credit_default_expiry_days)
        )
    else:
        effective_expiry = None

    fingerprint = grant_fingerprint(
        organization_id=organization_id,
        amount=amount,
        reason=reason,
        source_ref=source_ref,
        scope=scope,
        expires_at=intent_expiry,
    )
    if existing is not None:
        _reject_fingerprint_mismatch(existing, fingerprint)
        return await _replayed_grant_result(db, existing)
    # Judged only for a new grant, so a retry still replays after its expiry passes.
    if intent_expiry is not None:
        now = datetime.now(UTC)
        if intent_expiry < now + _MIN_LOT_LIFETIME:
            raise GrantRejected(422, "expires_at must be at least one hour from now")
        if intent_expiry > _one_year_after(now):
            raise GrantRejected(422, "expires_at must be at most one year from now")

    org = await NorthRouterBillingAdapter(db, settings).ensure_org(organization_id)
    lot_id: uuid.UUID | None = None
    lot_source_ref: str | None = None
    lot_reused = False
    if scope != "general":
        lot_source_ref = source_ref or idempotency_key
        if len(lot_source_ref) > 255:
            raise GrantRejected(422, "source_ref is too long")
        await lock_org(db, org.id)
        existing_lot = await db.scalar(
            select(NrCreditLot).where(
                NrCreditLot.org_id == org.id,
                NrCreditLot.source_ref == lot_source_ref,
            )
        )
        if existing_lot is not None:
            if existing_lot.scope != scope or _money(existing_lot.amount) != amount:
                raise GrantRejected(409, "source_ref was already used for a different credit lot")
            if intent_expiry is not None and _aware(existing_lot.expires_at) != intent_expiry:
                raise GrantRejected(409, "source_ref was already used for a different credit lot")
            lot_id = existing_lot.id
            lot_reused = True
            effective_expiry = _aware(existing_lot.expires_at)
        else:
            lot_id = uuid.uuid4()

    event_values: dict[str, Any] = {
        "idempotency_key": idempotency_key,
        "payload_fingerprint": fingerprint,
        "source_ref": lot_source_ref if scope != "general" else source_ref,
        "org_id": org.id,
        "amount": amount,
        "reason": reason,
        "principal": principal,
        "created_at": datetime.now(UTC),
        "scope": scope,
        "expires_at": effective_expiry,
    }
    if not await insert_if_absent(db, NrGrantEvent, event_values, ["idempotency_key"]):
        existing = await db.get(NrGrantEvent, idempotency_key, populate_existing=True)
        if existing is None:
            raise RuntimeError("Grant idempotency record was not visible after a key collision")
        _reject_fingerprint_mismatch(existing, fingerprint)
        return await _replayed_grant_result(db, existing)

    ledger_type = "grant" if amount > 0 else "refund"
    ledger_ref = grant_ledger_ref(idempotency_key)
    if scope == "general":
        await post_ledger(db, org_id=org.id, entry_type=ledger_type, amount=amount, ref=ledger_ref, description=reason)
        money_moved = True
    else:
        if lot_id is not None and await db.get(NrCreditLot, lot_id) is None:
            inserted = await insert_if_absent(
                db,
                NrCreditLot,
                {
                    "id": lot_id,
                    "org_id": org.id,
                    "scope": scope,
                    "amount": amount,
                    "remaining": amount,
                    "expires_at": effective_expiry,
                    "source_ref": lot_source_ref,
                    "created_at": datetime.now(UTC),
                },
                ["org_id", "source_ref"],
                conflict_where=NrCreditLot.source_ref.is_not(None),
            )
            if not inserted:
                existing_lot = await db.scalar(
                    select(NrCreditLot).where(
                        NrCreditLot.org_id == org.id,
                        NrCreditLot.source_ref == lot_source_ref,
                    )
                )
                if existing_lot is None:
                    raise RuntimeError("Credit lot source reference collision was not visible")
                if existing_lot.scope != scope or _money(existing_lot.amount) != amount:
                    raise GrantRejected(409, "source_ref was already used for a different credit lot")
                if intent_expiry is not None and _aware(existing_lot.expires_at) != intent_expiry:
                    raise GrantRejected(409, "source_ref was already used for a different credit lot")
                lot_id = existing_lot.id
                lot_reused = True
                effective_expiry = _aware(existing_lot.expires_at)
        # Keyed on the lot rather than the idempotency key, so the lazy allotment
        # (apply_due_credit) and a scheduled push for the same month never both
        # write a grant entry for one lot.
        scoped_ref = f"{LOT_GRANT_REF_PREFIX}{lot_id}"
        landed = await post_ledger(
            db,
            org_id=org.id,
            entry_type="grant",
            amount=amount,
            ref=scoped_ref,
            description=reason,
            scope=scope,
        )
        money_moved = landed and not lot_reused
        ledger_ref = scoped_ref
    ledger_entry = await db.scalar(
        select(NrLedgerEntry).where(NrLedgerEntry.type == ledger_type, NrLedgerEntry.ref == ledger_ref)
    )
    if ledger_entry is None:
        raise RuntimeError("Grant ledger entry was not created")
    await db.refresh(org)
    event = await db.get(NrGrantEvent, idempotency_key)
    if event is None:
        raise RuntimeError("Grant idempotency record disappeared during processing")
    event.ledger_entry_id = ledger_entry.id
    event.balance_after = org.balance
    result: dict[str, Any] = {
        "granted": money_moved,
        "replayed": not money_moved,
        "amount": str(amount),
        "ledger_entry_id": str(ledger_entry.id),
        "balance_after": str(org.balance),
        "ledger_type": ledger_type,
    }
    if scope != "general":
        result.update(
            {
                "scope": scope,
                "lot_id": str(lot_id) if lot_id is not None else None,
                "expires_at": effective_expiry.isoformat() if effective_expiry is not None else None,
            }
        )
    return result


async def apply_status(
    db: AsyncSession,
    org: NrOrg,
    *,
    status: str,
    reason: str,
    effective_at: datetime,
    principal: str,
) -> tuple[bool, str]:
    """Apply a status decision unless a newer one is in force, and record it either way.

    Takes the organization lock. Returns whether it applied and the status it
    came from. Does not commit.
    """
    await lock_org(db, org.id)
    await db.refresh(org)
    current_effective_at = _aware(org.status_effective_at)
    applied = current_effective_at is None or effective_at > current_effective_at
    from_status = org.status
    if applied:
        org.status = status
        org.suspend_reason = reason if status == "suspended" else None
        org.status_effective_at = effective_at
    db.add(
        NrStatusEvent(
            org_id=org.id,
            from_status=from_status,
            to_status=status,
            reason=reason,
            effective_at=effective_at,
            applied=applied,
            principal=principal,
            created_at=datetime.now(UTC),
        )
    )
    await db.flush()
    return applied, from_status
