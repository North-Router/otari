"""Session-scoped implementation of Otari's deployment-paid billing port."""

import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from gateway.core.addresses import stored_address
from gateway.exceptions.organizations_exceptions import OrganizationNotFoundError
from gateway.ports.billing_port import BilledModel, BillingPort, InsufficientFundsError, ToolUse
from gateway.services.tenancy import OrganizationService
from northrouter_billing.fx import (
    Conversion,
    FxRateTooOldError,
    FxRateUnavailableError,
    RateBook,
    instance_names,
    price_currency,
)
from northrouter_billing.models import (
    MODEL_CATEGORIES,
    PAID_IN_TYPES,
    NrCreditLot,
    NrHold,
    NrLedgerEntry,
    NrModelRule,
    NrOrg,
    NrSignupGrant,
    _money,
)
from northrouter_billing.settings import BillingSettings, current_settings

# Passthrough commits the hold before provider dispatch, so a crash before
# release must not strand funds forever.
HOLD_TTL = timedelta(hours=1)
_SUSPENDED_MESSAGE = "This organization is suspended; sign in at northrouter.ca to review your account details."
# Told to an organization whose only funds are free credit, when it calls something that credit does not cover.
_FREE_CREDIT_ONLY_MESSAGE = "Free credit only pays for free-tier models; add funds to use this one."
# Told when a call is priced in a currency no exchange rate has been stored for yet.
_FX_UNAVAILABLE_MESSAGE = "Pricing for this model is temporarily unavailable; try again in a few minutes."
_ZERO = Decimal("0.000000")
# Derives a keyed charge's ledger ref, so the same key always names the same row.
_CHARGE_KEY_NAMESPACE = uuid.UUID("5d0a3c1e-8f4b-4e7a-9c2d-6b1f0e3a7c59")
_SCOPE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
logger = logging.getLogger(__name__)


def expired_condition(now: datetime) -> ColumnElement[bool]:
    """Predicate matching holds whose expiration time has passed."""
    return NrHold.expires_at <= now


def _utc(value: datetime) -> datetime:
    """Normalize SQLite's naive datetime values to UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def unexpired_lot_condition(now: datetime) -> ColumnElement[bool]:
    """Predicate matching lots that have not expired."""
    return (NrCreditLot.expires_at.is_(None)) | (NrCreditLot.expires_at > now)


async def lot_balance(session: AsyncSession, org_id: uuid.UUID, now: datetime, *, scope: str | None = None) -> Decimal:
    """Sum positive remaining credit in unexpired lots, optionally within one scope."""
    query = select(func.coalesce(func.sum(NrCreditLot.remaining), 0)).where(
        NrCreditLot.org_id == org_id,
        NrCreditLot.remaining > 0,
        unexpired_lot_condition(now),
    )
    if scope is not None:
        query = query.where(NrCreditLot.scope == scope)
    return _money(await session.scalar(query) or 0)


def _resolve_rule(rules: Mapping[tuple[str, str], NrModelRule], instance: str, model: str) -> NrModelRule | None:
    """The rule for ``model`` on ``instance``, or ``None`` when none applies.

    The most specific name decides, so a region's own rule overrides its provider's.
    A rule with a corrupt category or scope applies as none, which bills the call as paid.
    """
    for name in instance_names(instance):
        rule = rules.get((name, model))
        if rule is None:
            continue
        if rule.category not in MODEL_CATEGORIES:
            return None
        if rule.free_tier_scope is not None and not _SCOPE_PATTERN.fullmatch(rule.free_tier_scope):
            return None
        return rule
    return None


async def _model_rule(session: AsyncSession, billed: BilledModel | None) -> NrModelRule | None:
    """The rule for the provider instance and exact model a call is billed on.

    A call that names no instance has none, so it is billed as paid.
    """
    if billed is None or billed.instance is None:
        return None
    names = instance_names(billed.instance)
    rules = await session.scalars(
        select(NrModelRule).where(NrModelRule.provider.in_(names), NrModelRule.model == billed.model)
    )
    return _resolve_rule({(rule.provider, rule.model): rule for rule in rules}, billed.instance, billed.model)


def _has_minimum_available(available: Decimal, settings: BillingSettings) -> bool:
    return available > 0 and available >= settings.min_available


async def insert_if_absent(
    session: AsyncSession,
    model: Any,
    values: dict[str, Any],
    conflict_columns: list[str],
    *,
    conflict_where: ColumnElement[bool] | None = None,
) -> bool:
    """Insert a row unless a concurrent writer already claimed the conflict key.

    ``on_conflict_do_nothing`` is dialect-specific, so the SQLite and PostgreSQL
    insert constructs are chosen from the bound dialect; other dialects check
    before inserting. Returns True only when this call inserted the row.
    """
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        sqlite_stmt = (
            sqlite_insert(model)
            .values(**values)
            .on_conflict_do_nothing(index_elements=conflict_columns, index_where=conflict_where)
        )
        result = await session.execute(sqlite_stmt)
        return bool(getattr(result, "rowcount", 0) == 1)
    if dialect == "postgresql":
        pg_stmt = (
            pg_insert(model)
            .values(**values)
            .on_conflict_do_nothing(index_elements=conflict_columns, index_where=conflict_where)
        )
        result = await session.execute(pg_stmt)
        return bool(getattr(result, "rowcount", 0) == 1)
    existing = await session.scalar(
        select(model).where(*(getattr(model, name) == values[name] for name in conflict_columns))
    )
    if existing is not None:
        return False
    session.add(model(**values))
    await session.flush()
    return True


async def lock_org(session: AsyncSession, org_id: uuid.UUID) -> None:
    """Take the organization's row lock (PostgreSQL) or the write lock (SQLite) until the transaction ends."""
    await session.execute(update(NrOrg).where(NrOrg.id == org_id).values(updated_at=datetime.now(UTC)))


async def post_ledger(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    entry_type: str,
    amount: Decimal,
    ref: str,
    description: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    api_key_id: str | None = None,
    metadata_json: str | None = None,
    scope: str = "general",
    details: Mapping[str, Any] | None = None,
) -> bool:
    """Insert a ledger entry and update ``nr_orgs.balance`` atomically under the org row lock.

    The balance is updated only when the ledger insert actually lands
    (``rowcount == 1``), so idempotent replays never double-apply a credit or
    debit. ``details`` sets the entry's optional audit columns (source amount,
    rate, provider and model).
    """
    await session.flush()
    await lock_org(session, org_id)
    now = datetime.now(UTC)
    normalized_amount = _money(amount)
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "org_id": org_id,
        "type": entry_type,
        "amount": normalized_amount,
        "ref": ref,
        "created_at": now,
        "actor_user_id": actor_user_id,
        "api_key_id": api_key_id,
        "description": description,
        "metadata_json": metadata_json,
        "scope": scope,
        **(details or {}),
    }
    if not await insert_if_absent(session, NrLedgerEntry, values, ["type", "ref"]):
        return False

    if scope != "general":
        delta = _ZERO
    elif entry_type in PAID_IN_TYPES:
        delta = normalized_amount
    elif entry_type == "consume":
        delta = -normalized_amount
    else:
        delta = _ZERO

    if delta != _ZERO:
        await session.execute(
            update(NrOrg).where(NrOrg.id == org_id).values(balance=NrOrg.balance + delta, updated_at=now)
        )
        org_in_session = await session.get(NrOrg, org_id)
        if org_in_session is not None:
            await session.refresh(org_in_session)
            # Imported here: notifications builds on this module's helpers.
            from northrouter_billing.notifications import balance_changed

            after = _money(org_in_session.balance)
            await balance_changed(
                session, org_id=org_id, before=_money(after - delta), after=after, cause=f"{entry_type}:{ref}"
            )
    return True


async def held_amount(session: AsyncSession, org_id: uuid.UUID, now: datetime) -> Decimal:
    """What the organization's unexpired open holds claim."""
    held = await session.scalar(
        select(func.coalesce(func.sum(NrHold.amount), 0)).where(
            NrHold.org_id == org_id,
            NrHold.state == "open",
            ~expired_condition(now),
        )
    )
    return _money(held or 0)


class NorthRouterInsufficientFundsError(InsufficientFundsError):
    """Refusal that keeps the judged amount readable, as the overlay's gates promise.

    Upstream's port error dropped its ``available`` attribute as unread by core;
    the overlay's gates and their tests read it, so the adapter raises this
    subclass, which the port explicitly allows an adapter to do.
    """

    def __init__(self, available: Decimal, message: str | None = None, *, action_url: str | None = None) -> None:
        super().__init__(available, message, action_url=action_url)
        self.available = available


def _single_currency(model: Conversion, tools: Conversion) -> Conversion | None:
    """The one conversion a whole charge was made at, or ``None`` when its parts used different currencies."""
    if tools.source_amount == 0:
        return model
    if model.source_amount == 0:
        return tools
    if model.source_currency != tools.source_currency:
        return None
    return Conversion(
        _money(model.source_amount + tools.source_amount),
        model.source_currency,
        _money(model.credits + tools.credits),
        model.rate,
        model.rate_id,
    )


async def _record_charge_fx(
    session: AsyncSession, refs: list[str], conversion: Conversion, billed: BilledModel | None
) -> None:
    """Write the rate and attribution onto every ledger row of one charge.

    A charge drawn from several lots spans several rows; the source amount is
    split across them in proportion to their credits, the last row taking the
    remainder, so the rows still add up to exactly what core priced.

    ``conversion`` is required: rows are inserted unstamped and stamped here, in
    the same transaction, and every consume ref of a charge reaches this function
    (the tools' part through its own call) — keep it that way when adding writers.
    A CHECK on the table cannot express the invariant (insert precedes the stamp),
    so the signature states the guarantee; nothing enforces it at runtime.
    """
    rows = list(
        await session.scalars(
            select(NrLedgerEntry)
            .where(NrLedgerEntry.type == "consume", NrLedgerEntry.ref.in_(refs))
            .order_by(NrLedgerEntry.amount, NrLedgerEntry.id)
        )
    )
    if not rows:
        return
    total = _money(sum((_money(row.amount) for row in rows), _ZERO))
    assigned = _ZERO
    for index, row in enumerate(rows):
        if billed is not None:
            row.provider = billed.provider
            row.instance = billed.instance
            row.model = billed.model
        row.source_currency = conversion.source_currency
        row.fx_rate = conversion.rate
        row.fx_rate_id = conversion.rate_id
        if index == len(rows) - 1:
            row.source_amount = _money(conversion.source_amount - assigned)
        else:
            share = _money(conversion.source_amount * _money(row.amount) / total) if total > 0 else _ZERO
            row.source_amount = share
            assigned = _money(assigned + share)
    await session.flush()


class NorthRouterBillingAdapter(BillingPort):
    """Billing adapter whose writes remain part of Otari's request transaction."""

    def __init__(self, session: AsyncSession | None, settings: BillingSettings | None = None) -> None:
        self.session = session
        self._settings = settings

    @property
    def settings(self) -> BillingSettings:
        return self._settings if self._settings is not None else current_settings()

    def _session(self) -> AsyncSession:
        if self.session is None:
            raise RuntimeError("NorthRouterBillingAdapter requires a request database session")
        return self.session

    def _refuse(self, available: Decimal, message: str | None = None) -> NorthRouterInsufficientFundsError:
        """A refusal carrying the link where the organization adds funds, when one is configured."""
        return NorthRouterInsufficientFundsError(available, message, action_url=self.settings.billing_url)

    async def _call_currencies(self, billed: BilledModel | None, tools: frozenset[str]) -> set[str]:
        """The currencies a call's charge will be priced in: its provider's, and the tools' if it runs any."""
        currencies = {await price_currency(self._session(), billed.instance if billed else None, self.settings)}
        if tools:
            currencies.add(self.settings.tool_price_currency)
        return currencies

    def _gate_rates(self) -> RateBook:
        """The rates a gate in front of a new call may use: none older than the configured limit."""
        return RateBook(self._session(), refuse_older_than=timedelta(hours=self.settings.fx_refuse_after_hours))

    async def _rates_ready(self, billed: BilledModel | None, tools: frozenset[str]) -> bool:
        """Whether every currency the call is priced in can be turned into credits at a recent enough rate."""
        book = self._gate_rates()
        try:
            for currency in await self._call_currencies(billed, tools):
                await book.convert(_ZERO, currency)
        except FxRateTooOldError as exc:
            logger.error("%s; refusing calls priced in %s until a refresh lands", exc, exc.currency)
            return False
        except FxRateUnavailableError as exc:
            logger.error("No %s exchange rate is stored; refusing calls priced in it", exc.currency)
            return False
        return True

    async def _find(self, organization_id: uuid.UUID) -> NrOrg | None:
        # Re-read the row even when the session holds it, so a gate never decides on a stale balance or status.
        return await self._session().scalar(
            select(NrOrg).where(NrOrg.otari_org_id == organization_id).execution_options(populate_existing=True)
        )

    async def ensure_org(self, organization_id: uuid.UUID) -> NrOrg:
        """The organization's billing row, created on first use for an Otari organization that exists."""
        session = self._session()
        org = await self._find(organization_id)
        if org is not None:
            return org

        if not await OrganizationService(session, membership_listener=None).has_organization(organization_id):
            raise OrganizationNotFoundError(organization_id)

        await insert_if_absent(
            session,
            NrOrg,
            {
                "id": uuid.uuid4(),
                "otari_org_id": organization_id,
                "status": "active",
                "balance": _ZERO,
                "created_at": datetime.now(UTC),
                "updated_at": datetime.now(UTC),
            },
            ["otari_org_id"],
        )
        org = await self._find(organization_id)
        if org is None:
            raise RuntimeError("Organization insert did not produce a billing row")
        return org

    async def apply_due_credit(self, *, organization_id: uuid.UUID) -> None:
        """Grant nothing: free credit arrives only as grants the billing service makes."""
        del organization_id

    async def on_signup(self, *, organization_id: uuid.UUID, email: str) -> None:
        """Grant the signup's free credit to the organization the signup just founded.

        Runs inside the signup's unit of work, so the credit commits with the account or not at
        all. Two claims keep the money honest: the grant's idempotency key is the organization,
        so the same organization can never be credited twice, and the keyed-address claim
        (``NrSignupGrant``) means one address earns the credit once, even by deleting its
        account and signing up again. A zero amount (the default) grants and claims nothing, so
        turning the knob on later still funds whoever signs up after it. The billing row is
        created either way: purchases are open across the board (nr_0016) and checkout refuses
        an organization with no row, so the row is what provisions a self-serve signup to
        self-fund.
        """
        await self.ensure_org(organization_id)
        amount = self.settings.signup_grant_credits
        if amount <= 0 or self.settings.signup_claim_key is None:
            # The settings refuse a positive grant without a claim key; the None check keeps
            # this fail-closed even against a hand-built settings object.
            return
        address = stored_address(email)
        if address is None:
            # Fail closed: an address core would not store earns nothing.
            return
        # Keyed, not a bare hash: an unkeyed hash of an email is a lookup oracle for anyone who
        # reads the table, and the claim deliberately outlives the account it was earned by.
        digest = hmac.new(
            self.settings.signup_claim_key.encode("utf-8"), address.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        session = self._session()
        if await session.get(NrSignupGrant, digest) is not None:
            return
        session.add(NrSignupGrant(address_hash=digest, organization_id=organization_id))
        # The primary key is the backstop arbiter (the user table already serializes one address's
        # signups): a collision fails this signup loudly rather than funding one address twice.
        await session.flush()
        # Deferred import: grants.py imports this module for its write primitives.
        from northrouter_billing.grants import apply_grant

        await apply_grant(
            session,
            organization_id=organization_id,
            amount=amount,
            idempotency_key=f"signup:{organization_id}",
            reason="Signup free credit",
            principal="signup",
            settings=self.settings,
            scope="free_tier",
        )

    async def free_tier_offerings(self, offerings: frozenset[tuple[str, str]]) -> frozenset[tuple[str, str]]:
        """The offerings a model rule gives a free-credit scope, judged as a charge on them would be."""
        if not offerings:
            return frozenset()
        rules = {
            (rule.provider, rule.model): rule
            for rule in await self._session().scalars(
                select(NrModelRule).where(NrModelRule.model.in_({model for _, model in offerings}))
            )
        }
        return frozenset(
            (instance, model)
            for instance, model in offerings
            if (rule := _resolve_rule(rules, instance, model)) is not None and rule.free_tier_scope is not None
        )

    async def require_funds_on_deposit(
        self,
        *,
        organization_id: uuid.UUID,
        billed: BilledModel | None,
        tools: frozenset[str],
        actor_user_id: uuid.UUID | None,
        api_key_id: str | None = None,
    ) -> None:
        # NorthRouter funds do not differ per API key, so the key is accepted
        # for port compatibility and ignored.
        del actor_user_id, api_key_id
        org = await self._find(organization_id)
        if org is None:
            raise self._refuse(_ZERO)
        available = _money(org.balance)
        if org.status != "active":
            raise self._refuse(available, _SUSPENDED_MESSAGE)
        # Refused before any work, so a call is never served that could not be charged.
        if not await self._rates_ready(billed, tools):
            raise self._refuse(available, _FX_UNAVAILABLE_MESSAGE)
        rule = await _model_rule(self._session(), billed)
        if rule is not None and rule.free_tier_scope is not None:
            scoped = await lot_balance(self._session(), org.id, datetime.now(UTC), scope=rule.free_tier_scope)
            if scoped > 0 or _has_minimum_available(available, self.settings):
                return
            raise self._refuse(_money(available + scoped))
        if not _has_minimum_available(available, self.settings):
            free_credit = await lot_balance(self._session(), org.id, datetime.now(UTC))
            raise self._refuse(available, _FREE_CREDIT_ONLY_MESSAGE if free_credit > 0 else None)

    async def has_funds_on_deposit(
        self,
        *,
        organization_id: uuid.UUID,
        billed: BilledModel | None,
        tools: frozenset[str],
        actor_user_id: uuid.UUID | None,
    ) -> bool:
        del actor_user_id
        org = await self._find(organization_id)
        if org is None or org.status != "active":
            return False
        if not await self._rates_ready(billed, tools):
            return False
        available = _money(org.balance)
        rule = await _model_rule(self._session(), billed)
        if rule is not None and rule.free_tier_scope is not None:
            scoped = await lot_balance(self._session(), org.id, datetime.now(UTC), scope=rule.free_tier_scope)
            return scoped > 0 or _has_minimum_available(available, self.settings)
        return _has_minimum_available(available, self.settings)

    async def concurrency_limit(
        self, *, organization_id: uuid.UUID, billed: BilledModel, actor_user_id: uuid.UUID | None
    ) -> int | None:
        del organization_id, billed, actor_user_id
        return self.settings.concurrency_limit

    async def require_unheld_funds(self, *, organization_id: uuid.UUID) -> None:
        session = self._session()
        org = await self._find(organization_id)
        if org is None:
            raise self._refuse(_ZERO)
        # A held request's charge carries no billed model and so never draws a lot;
        # counting free credit here would let a free-only org pass a hold its charge
        # can only pay by driving the paid balance negative.
        available = _money(org.balance - await held_amount(session, org.id, datetime.now(UTC)))
        if org.status != "active":
            raise self._refuse(available, _SUSPENDED_MESSAGE)
        if not await self._rates_ready(None, frozenset()):
            raise self._refuse(available, _FX_UNAVAILABLE_MESSAGE)
        if not _has_minimum_available(available, self.settings):
            raise self._refuse(available)

    async def hold_for_call(
        self,
        *,
        organization_id: uuid.UUID,
        amount: Decimal,
        billed: BilledModel,
        actor_user_id: uuid.UUID | None,
        api_key_id: str | None,
        lasts: timedelta,
        hold_id: str,
    ) -> Decimal:
        """Hold a call's estimate under ``hold_id`` until ``lasts`` runs out; returns what was held.

        ``amount`` is in the price-list currency of ``billed``'s instance and is
        held in credits; the return is the share of ``amount`` held. A free-tier
        call draws its scoped credit first and never takes the paid balance
        below zero, so only the share that credit leaves uncovered is held, and
        no more than the paid balance has.
        """
        del actor_user_id, api_key_id
        amount = _money(amount)
        if amount <= 0:
            return _ZERO
        session = self._session()
        rule = await _model_rule(session, billed)
        scope = rule.free_tier_scope if rule is not None else None
        currency = await price_currency(session, billed.instance, self.settings)
        return await self._place_hold(
            organization_id, amount, currency, hold_id=hold_id, lasts=lasts, free_tier_scope=scope
        )

    async def hold(self, *, organization_id: uuid.UUID, amount: Decimal, hold_id: str) -> None:
        """Claim ``amount`` (core's price-list currency, as a held call names no model) in credits."""
        amount = _money(amount)
        if amount <= 0:
            return
        await self._place_hold(
            organization_id, amount, self.settings.price_currency_default, hold_id=hold_id, lasts=HOLD_TTL
        )

    async def _place_hold(
        self,
        organization_id: uuid.UUID,
        amount: Decimal,
        currency: str,
        *,
        hold_id: str,
        lasts: timedelta,
        free_tier_scope: str | None = None,
    ) -> Decimal:
        session = self._session()
        org = await self._find(organization_id)
        if org is None:
            raise self._refuse(_ZERO)
        # Lock before reading the balance, so overlapping holds decide one at a time.
        await lock_org(session, org.id)
        await session.refresh(org)
        now = datetime.now(UTC)
        existing = await session.scalar(select(NrHold).where(NrHold.hold_id == hold_id))
        if existing is not None:
            # A name is held once; placing it again claims nothing more.
            logger.warning("Hold %s for organization %s was already placed", hold_id, organization_id)
            if existing.state != "open" or _utc(existing.expires_at) <= now:
                return _ZERO
            return _money(existing.source_amount if existing.source_amount is not None else existing.amount)
        # See require_unheld_funds: a hold's charge never draws a lot, so lots never
        # count toward what a hold may claim.
        available = _money(org.balance - await held_amount(session, org.id, now))
        if org.status != "active":
            raise self._refuse(available, _SUSPENDED_MESSAGE)
        try:
            conversion = await self._gate_rates().convert(amount, currency)
        except FxRateUnavailableError:
            raise self._refuse(available, _FX_UNAVAILABLE_MESSAGE) from None
        credits = conversion.credits
        source_amount = amount
        if free_tier_scope is not None:
            uncovered = _money(credits - await lot_balance(session, org.id, now, scope=free_tier_scope))
            credits = _money(min(uncovered, max(available, _ZERO)))
            if credits <= 0:
                return _ZERO
            if credits < conversion.credits:
                # The share of core's amount this hold stands for, so what it returns is in core's currency.
                source_amount = _money(amount * credits / conversion.credits)
        elif available < credits:
            raise self._refuse(available)
        hold = NrHold(
            org_id=org.id,
            amount=credits,
            state="open",
            created_at=now,
            expires_at=now + lasts,
            hold_id=hold_id,
            source_amount=source_amount,
            source_currency=conversion.source_currency,
        )
        session.add(hold)
        await session.flush()
        hold.ref = f"hold:{hold.id}"
        await post_ledger(
            session,
            org_id=org.id,
            entry_type="hold",
            amount=credits,
            ref=hold.ref,
            details={
                "source_amount": source_amount,
                "source_currency": conversion.source_currency,
                "fx_rate": conversion.rate,
                "fx_rate_id": conversion.rate_id,
            },
        )
        return source_amount

    async def release_hold(self, *, organization_id: uuid.UUID, amount: Decimal, hold_id: str) -> None:
        """Release the open hold named ``hold_id``; one already released or never placed lands nothing.

        A hold placed before holds were named is matched by its amount instead,
        preferring one that has not expired. Those all predate CAD credits, so
        their amount is the one core held.
        """
        amount = _money(amount)
        session = self._session()
        org = await self._find(organization_id)
        if org is None:
            logger.warning("No billing organization found for %s when releasing hold %s", organization_id, hold_id)
            return
        now = datetime.now(UTC)
        hold = await session.scalar(
            select(NrHold)
            .where(NrHold.org_id == org.id, NrHold.hold_id == hold_id, NrHold.state == "open")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if hold is None and amount > 0:
            hold = await session.scalar(
                select(NrHold)
                .where(
                    NrHold.org_id == org.id,
                    NrHold.hold_id.is_(None),
                    NrHold.amount == amount,
                    NrHold.state == "open",
                )
                .order_by(case((expired_condition(now), 1), else_=0), NrHold.created_at, NrHold.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
        if hold is None:
            logger.debug("No open hold %s for organization %s; nothing to release", hold_id, organization_id)
            return
        hold.state = "released"
        hold.released_at = now
        await post_ledger(session, org_id=org.id, entry_type="release", amount=hold.amount, ref=f"release:{hold.id}")
        await session.flush()

    # Core's ``charge`` also takes ``sponsored``. It is left out on purpose: the gateway puts a
    # request on sponsored terms only when the port's ``charge`` accepts that keyword, and this
    # overlay offers no sponsorship.
    async def charge(  # type: ignore[override]
        self,
        *,
        organization_id: uuid.UUID,
        amount: Decimal,
        billed: BilledModel | None,
        tools: Mapping[str, ToolUse],
        description: str | None = None,
        actor_user_id: uuid.UUID | None = None,
        api_key_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Debit a served call: ``amount`` is in core's price-list currency and is converted to credits here.

        The tools' part converts at the tool currency and the rest at the
        provider's, each at the newest stored rate.
        """
        amount = _money(amount)
        if amount < 0:
            raise ValueError("A charge amount cannot be negative")
        org = await self.ensure_org(organization_id)
        session = self._session()
        await lock_org(session, org.id)
        await session.refresh(org)
        now = datetime.now(UTC)
        if idempotency_key is None:
            charge_id = uuid.uuid4()
        else:
            # A keyed charge always lands its main row, whose (type, ref) is unique, so a replay finds it.
            charge_id = uuid.uuid5(_CHARGE_KEY_NAMESPACE, f"{org.id}:{idempotency_key}")
            if await session.scalar(
                select(NrLedgerEntry.id).where(
                    NrLedgerEntry.type == "consume", NrLedgerEntry.ref == f"charge:{charge_id}"
                )
            ):
                logger.debug("Charge %s for organization %s already landed", idempotency_key, organization_id)
                return
        book = RateBook(session)
        tool_source = _money(min(sum((_money(usage.amount) for usage in tools.values()), _ZERO), amount))
        model_conversion = await book.convert(
            _money(amount - tool_source),
            await price_currency(session, billed.instance if billed is not None else None, self.settings),
        )
        tool_conversion = await book.convert(tool_source, self.settings.tool_price_currency)
        source_amount = amount
        amount = _money(model_conversion.credits + tool_conversion.credits)
        rule = await _model_rule(session, billed)
        scope = rule.free_tier_scope if rule is not None else None
        category = rule.category if rule is not None else "other"
        audit: dict[str, Any] = {
            "billed": (
                {
                    "provider": billed.provider,
                    "instance": billed.instance,
                    "model": billed.model,
                    "open_weights": billed.open_weights,
                }
                if billed is not None
                else None
            ),
            "tools": {
                name: {"calls": usage.calls, "amount": str(_money(usage.amount))} for name, usage in tools.items()
            },
            # ``tools`` amounts above are in the tool currency; these say how each part became credits.
            "fx": {"model": model_conversion.audit(), "tools": tool_conversion.audit()},
            "source_amount": str(source_amount),
        }
        # Every ledger row this charge writes, so its rate can be recorded on each.
        refs: list[str] = []
        paid = amount
        if scope is not None:
            # Free credit pays for the model's share only; gateway-run tools are paid usage.
            tool_share = _money(min(tool_conversion.credits, amount))
            model_share = await self._charge_free_credit(
                org,
                scope,
                _money(amount - tool_share),
                tool_share=tool_share,
                now=now,
                charge_id=charge_id,
                refs=refs,
                audit=audit,
                description=description,
                actor_user_id=actor_user_id,
                api_key_id=api_key_id,
            )
            paid = _money(tool_share + model_share)

        single = _single_currency(model_conversion, tool_conversion)
        # Parts priced in different currencies get a row each, so every row carries one currency's
        # price and rate. The tools' part is always paid, never free credit, so it splits off the
        # paid row alone.
        tool_paid = _money(min(tool_conversion.credits, paid)) if single is None else _ZERO
        model_paid = _money(paid - tool_paid)
        if model_paid > 0 or amount == 0 or idempotency_key is not None:
            refs.append(f"charge:{charge_id}")
            await post_ledger(
                session,
                org_id=org.id,
                entry_type="consume",
                amount=model_paid,
                ref=f"charge:{charge_id}",
                description=description,
                actor_user_id=actor_user_id,
                api_key_id=api_key_id,
                metadata_json=json.dumps(audit, sort_keys=True, separators=(",", ":")),
            )
        if tool_paid > 0:
            await post_ledger(
                session,
                org_id=org.id,
                entry_type="consume",
                amount=tool_paid,
                ref=f"charge:{charge_id}:tools",
                description=description,
                actor_user_id=actor_user_id,
                api_key_id=api_key_id,
                metadata_json=json.dumps({**audit, "part": "tools"}, sort_keys=True, separators=(",", ":")),
            )
            await _record_charge_fx(session, [f"charge:{charge_id}:tools"], tool_conversion, billed)
        await _record_charge_fx(session, refs, single if single is not None else model_conversion, billed)

        if billed is not None and scope is None and org.ever_paid_model_at is None:
            org.ever_paid_model_at = now
        try:
            categories = json.loads(org.categories_used)
        except (TypeError, json.JSONDecodeError):
            categories = []
        if not isinstance(categories, list) or not all(isinstance(item, str) for item in categories):
            categories = []
        if billed is not None and category not in categories:
            categories.append(category)
            org.categories_used = json.dumps(categories, separators=(",", ":"))
        await session.flush()

    async def _charge_free_credit(
        self,
        org: NrOrg,
        scope: str,
        share: Decimal,
        *,
        tool_share: Decimal,
        now: datetime,
        charge_id: uuid.UUID,
        refs: list[str],
        audit: dict[str, Any],
        description: str | None,
        actor_user_id: uuid.UUID | None,
        api_key_id: str | None,
    ) -> Decimal:
        """Draw a free-tier model's ``share`` from ``scope``'s lots, soonest-expiring first.

        Returns what the paid balance owes for it. That never takes the balance
        below zero after ``tool_share``: the rest is absorbed as the free tier's
        cost, so using up free credit leaves no debt behind.
        """
        session = self._session()
        left = share
        if left > 0:
            lots = list(
                await session.scalars(
                    select(NrCreditLot)
                    .where(
                        NrCreditLot.org_id == org.id,
                        NrCreditLot.scope == scope,
                        NrCreditLot.remaining > 0,
                        unexpired_lot_condition(now),
                    )
                    .order_by(
                        case((NrCreditLot.expires_at.is_(None), 1), else_=0),
                        NrCreditLot.expires_at,
                        NrCreditLot.created_at,
                        NrCreditLot.id,
                    )
                    .with_for_update()
                )
            )
            for lot in lots:
                if left <= 0:
                    break
                draw = _money(min(_money(lot.remaining), left))
                if draw <= 0:
                    continue
                lot.remaining = _money(lot.remaining - draw)
                left = _money(left - draw)
                lot_audit = {**audit, "lot_id": str(lot.id)}
                refs.append(f"charge:{charge_id}:lot:{lot.id}")
                await post_ledger(
                    session,
                    org_id=org.id,
                    entry_type="consume",
                    amount=draw,
                    ref=f"charge:{charge_id}:lot:{lot.id}",
                    description=description,
                    actor_user_id=actor_user_id,
                    api_key_id=api_key_id,
                    metadata_json=json.dumps(lot_audit, sort_keys=True, separators=(",", ":")),
                    scope=scope,
                )

        absorbed = _money(max(left - max(_money(org.balance) - tool_share, _ZERO), _ZERO))
        if absorbed > 0:
            left = _money(left - absorbed)
            refs.append(f"charge:{charge_id}:absorbed")
            await post_ledger(
                session,
                org_id=org.id,
                entry_type="consume",
                amount=absorbed,
                ref=f"charge:{charge_id}:absorbed",
                description=description,
                actor_user_id=actor_user_id,
                api_key_id=api_key_id,
                metadata_json=json.dumps({**audit, "absorbed": True}, sort_keys=True, separators=(",", ":")),
                scope=scope,
            )
        return left
