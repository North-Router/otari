"""Overlay-owned billing tables, kept outside Otari's migration metadata."""

import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
    true,
)
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

MONEY_SCALE = Decimal("0.000001")
# Exchange rates keep more places than money, so a rate applied to a large amount stays exact to the cent.
RATE_SCALE = Decimal("0.0000000001")
# The largest magnitude ``Numeric(18, 6)`` holds.
MONEY_MAX = Decimal("999999999999.999999")
LEDGER_TYPES = ("grant", "consume", "hold", "release", "refund", "expire")
PAID_IN_TYPES = ("grant", "refund")
ORG_STATUSES = ("active", "suspended")
MODEL_CATEGORIES = ("text", "vision", "embedding", "audio", "other")
STRIPE_EVENT_OUTCOMES = ("applied", "ignored", "failed")
PURCHASE_LIMIT_ACTIONS = ("set", "removed")
# Mail owners and admins of an organization get, each of which a person may opt out of.
CUSTOMER_NOTIFICATION_KINDS = ("credits_added", "low_balance", "credits_exhausted")
# Mail to the addresses in NORTHROUTER_OPERATOR_ALERT_EMAILS.
OPERATOR_NOTIFICATION_KIND = "operator_alert"
NOTIFICATION_KINDS = (*CUSTOMER_NOTIFICATION_KINDS, OPERATOR_NOTIFICATION_KIND)
NOTIFICATION_STATES = ("pending", "sent", "skipped", "failed")


def _money(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal | int | str):
        raise TypeError("Billing amounts must be Decimal, int, or decimal text")
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("Billing amounts must be finite")
    return amount.quantize(MONEY_SCALE, rounding=ROUND_HALF_UP)


def _rate(value: Any) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal | int | str):
        raise TypeError("Exchange rates must be Decimal, int, or decimal text")
    rate = Decimal(value)
    if not rate.is_finite() or rate <= 0:
        raise ValueError("Exchange rates must be finite and positive")
    return rate.quantize(RATE_SCALE, rounding=ROUND_HALF_UP)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class UsdAmount(TypeDecorator[Decimal]):
    """Store money as a fixed-scale NUMERIC and reject binary floating-point input.

    The name predates CAD credits: balances and ledger amounts are now CAD, and a
    debit's provider-currency amount sits beside it in ``source_amount``.
    """

    impl = Numeric(18, 6)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else _money(value)


class RateAmount(TypeDecorator[Decimal]):
    """Store an exchange rate as a fixed-scale NUMERIC and reject binary floating-point input."""

    impl = Numeric(20, 10)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else _rate(value)


class BillingBase(DeclarativeBase):
    """Declarative registry owned by this overlay's Alembic chain."""


class NrOrg(BillingBase):
    """Billing state linked to an Otari organization UUID."""

    __tablename__ = "nr_orgs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    otari_org_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    suspend_reason: Mapped[str | None] = mapped_column(String(255))
    # When the billing service decided the current status; an older decision is ignored.
    status_effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    balance: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False, default=lambda: Decimal("0.000000"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )
    ever_paid_model_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    categories_used: Mapped[str] = mapped_column(String(128), nullable=False, server_default=text("'[]'"))
    low_balance_threshold: Mapped[Decimal | None] = mapped_column(UsdAmount())
    """Credits at or below which owners and admins are told the balance is low; ``None`` for the default."""
    # Each mail goes out once per crossing: sending disarms it, and the balance rising back above re-arms it.
    low_balance_armed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    exhausted_armed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    purchases_allowed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=true())
    """Whether the organization's owners and admins may buy credits. On for every organization
    since purchases opened (nr_0016); an operator can still stop one organization's purchases."""
    # An operator's purchase-limit override, in place of the automatic tier: either a tier of the
    # configured ladder, or explicit amounts. All ``None`` when there is none.
    purchase_limit_tier: Mapped[int | None] = mapped_column(Integer)
    purchase_limit_per_purchase: Mapped[Decimal | None] = mapped_column(UsdAmount())
    purchase_limit_window: Mapped[Decimal | None] = mapped_column(UsdAmount())
    purchase_limit_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """When the override stops applying; ``None`` for never."""

    __table_args__ = (CheckConstraint(_in_list("status", ORG_STATUSES), name="ck_nr_orgs_status"),)


class NrLedgerEntry(BillingBase):
    """Append-only money movement or hold lifecycle record."""

    __tablename__ = "nr_ledger_entries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    ref: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    api_key_id: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(String(500))
    metadata_json: Mapped[str | None] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String(64), nullable=False, server_default="general")
    # A debit's price-list amount and the rate that turned it into credits. A charge whose
    # parts are priced in different currencies writes the tools' part as a row of its own
    # (``charge:{id}:tools``), so each row describes one currency; ``metadata_json`` carries
    # every part.
    source_amount: Mapped[Decimal | None] = mapped_column(UsdAmount())
    source_currency: Mapped[str | None] = mapped_column(String(3))
    fx_rate: Mapped[Decimal | None] = mapped_column(RateAmount())
    fx_rate_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # What a charge was for, so spending can be summed without parsing metadata.
    provider: Mapped[str | None] = mapped_column(String(128))
    instance: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(255))

    __table_args__ = (
        CheckConstraint(_in_list("type", LEDGER_TYPES), name="ck_nr_ledger_type"),
        UniqueConstraint("type", "ref", name="uq_nr_ledger_type_ref"),
        Index("ix_nr_ledger_org_created", "org_id", "created_at", "id"),
        Index("ix_nr_ledger_org_type_created", "org_id", "type", "created_at"),
    )


class NrHold(BillingBase):
    """A hold that participates in the caller's transaction, named by the port's ``hold_id``."""

    __tablename__ = "nr_holds"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ref: Mapped[str | None] = mapped_column(String(255))
    # NULL only on holds placed before the port named them, which are matched by amount.
    hold_id: Mapped[str | None] = mapped_column(String(255))
    # The amount core held, in its price-list currency, which no longer equals
    # ``amount`` (credits) once a rate is applied; ``hold_for_call`` returns it.
    source_amount: Mapped[Decimal | None] = mapped_column(UsdAmount())
    source_currency: Mapped[str | None] = mapped_column(String(3))

    __table_args__ = (
        CheckConstraint("state IN ('open', 'released')", name="ck_nr_holds_state"),
        Index("ix_nr_holds_open", "org_id", "state", "amount"),
        Index("ix_nr_holds_state_expires", "state", "expires_at"),
        Index(
            "uq_nr_holds_hold_id",
            "hold_id",
            unique=True,
            sqlite_where=text("hold_id IS NOT NULL"),
            postgresql_where=text("hold_id IS NOT NULL"),
        ),
    )


class NrGrantEvent(BillingBase):
    """Idempotency record and original result for a machine-issued grant."""

    __tablename__ = "nr_grant_events"

    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    payload_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(255))
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    # Which credential authorized the grant: ``service``, ``service_previous`` or ``master``.
    principal: Mapped[str] = mapped_column(String(32), nullable=False)
    ledger_entry_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    balance_after: Mapped[Decimal | None] = mapped_column(UsdAmount())
    scope: Mapped[str] = mapped_column(String(64), nullable=False, server_default="general")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class NrCreditLot(BillingBase):
    """Scoped grant balance with its own optional expiration."""

    __tablename__ = "nr_credit_lots"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    scope: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    remaining: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_ref: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        Index("ix_nr_credit_lots_org_scope_expiry", "org_id", "scope", "expires_at"),
        Index(
            "uq_nr_credit_lots_org_source",
            "org_id",
            "source_ref",
            unique=True,
            sqlite_where=text("source_ref IS NOT NULL"),
            postgresql_where=text("source_ref IS NOT NULL"),
        ),
    )


class NrModelRule(BillingBase):
    """One model on one provider instance: its category, and the free-credit scope that pays for it, if any."""

    __tablename__ = "nr_model_rules"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # The provider instance name a request is served under (``lan_sovereign``), never its API type.
    provider: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    free_tier_scope: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint(_in_list("category", MODEL_CATEGORIES), name="ck_nr_model_rules_category"),
        UniqueConstraint("provider", "model", name="uq_nr_model_rules_provider_model"),
    )


class NrStatusEvent(BillingBase):
    """Audit record of every status decision received, whether or not it was applied."""

    __tablename__ = "nr_status_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    from_status: Mapped[str] = mapped_column(String(16), nullable=False)
    to_status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    applied: Mapped[bool] = mapped_column(Boolean, nullable=False)
    principal: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (Index("ix_nr_status_events_org_created", "org_id", "created_at"),)


class NrPurchaseLimitEvent(BillingBase):
    """Audit record of every purchase-limit override an operator set or removed."""

    __tablename__ = "nr_purchase_limit_events"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    tier: Mapped[int | None] = mapped_column(Integer)
    per_purchase: Mapped[Decimal | None] = mapped_column(UsdAmount())
    window: Mapped[Decimal | None] = mapped_column(UsdAmount())
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    principal: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        CheckConstraint(_in_list("action", PURCHASE_LIMIT_ACTIONS), name="ck_nr_purchase_limit_events_action"),
        Index("ix_nr_purchase_limit_events_org_created", "org_id", "created_at"),
    )


class NrFxRate(BillingBase):
    """One exchange rate as fetched, append-only, so every rate ever applied stays explainable."""

    __tablename__ = "nr_fx_rates"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    from_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    to_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rate: Mapped[Decimal] = mapped_column(RateAmount(), nullable=False)
    """What a debit applies: ``to_currency`` per one ``from_currency``, margin included."""
    base_rate: Mapped[Decimal] = mapped_column(RateAmount(), nullable=False)
    """The source's rate before the margin (Stripe's rate before its own FX fee)."""
    reference_rate: Mapped[Decimal | None] = mapped_column(RateAmount())
    reference_provider: Mapped[str | None] = mapped_column(String(32))
    margin_percent: Mapped[Decimal] = mapped_column(Numeric(9, 4), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    source_ref: Mapped[str | None] = mapped_column(String(255))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    """When the source last returned this same rate; what staleness is judged by."""

    __table_args__ = (Index("ix_nr_fx_rates_pair_fetched", "from_currency", "to_currency", "fetched_at"),)


class NrPriceCurrency(BillingBase):
    """The currency one provider instance's prices are in, when it is not the configured default."""

    __tablename__ = "nr_price_currencies"

    provider: Mapped[str] = mapped_column(String(128), primary_key=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class NrStripeCustomer(BillingBase):
    """The Stripe Customer an organization pays as, one per Stripe mode."""

    __tablename__ = "nr_stripe_customers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    livemode: Mapped[bool] = mapped_column(Boolean, nullable=False)
    stripe_customer_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (UniqueConstraint("org_id", "livemode", name="uq_nr_stripe_customers_org_mode"),)


class NrStripeCheckout(BillingBase):
    """A Checkout Session the overlay created: who asked, for how much, and whether it has been credited.

    The confirm route checks a session against this row before asking Stripe, and
    the per-user and per-organization creation limits count these rows.
    ``client_key`` is the dashboard's key for the attempt: a retry under it gets
    this session back without asking Stripe again.
    """

    __tablename__ = "nr_stripe_checkouts"

    session_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    client_key: Mapped[str] = mapped_column(String(128), nullable=False)
    credits: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """What the session charges before tax, in cents: the credits plus the service fee."""
    livemode: Mapped[bool] = mapped_column(Boolean, nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("org_id", "user_id", "client_key", name="uq_nr_stripe_checkouts_client_key"),
        Index("ix_nr_stripe_checkouts_org_created", "org_id", "created_at"),
        Index("ix_nr_stripe_checkouts_user_created", "user_id", "created_at"),
    )


class NrStripeEvent(BillingBase):
    """Every Stripe webhook event received: dedupe and audit, never the payload itself."""

    __tablename__ = "nr_stripe_events"

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    type: Mapped[str] = mapped_column(String(128), nullable=False)
    livemode: Mapped[bool] = mapped_column(Boolean, nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    object_id: Mapped[str | None] = mapped_column(String(255))
    detail: Mapped[str | None] = mapped_column(String(500))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (CheckConstraint(_in_list("outcome", STRIPE_EVENT_OUTCOMES), name="ck_nr_stripe_events_outcome"),)


class NrStripePayment(BillingBase):
    """A credited Checkout payment: the pointer refund and dispute arithmetic needs.

    Not a ledger of money. What a customer is shown about a payment is read from
    Stripe; this row holds what was credited and how much of it has been reversed.
    """

    __tablename__ = "nr_stripe_payments"

    checkout_session_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    payment_intent_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    org_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"), nullable=False)
    purchaser_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    credits_granted: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False)
    credits_reversed: Mapped[Decimal] = mapped_column(UsdAmount(), nullable=False, default=lambda: Decimal("0"))
    amount_total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """What the customer paid, tax included, in the currency's minor unit: the base refunds are prorated on."""
    amount_subtotal_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    livemode: Mapped[bool] = mapped_column(Boolean, nullable=False)
    disputed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dispute_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """When the payment was first disputed. Unlike ``disputed`` it stays set when a dispute is won,
    so a disputed purchase never counts towards a higher purchase limit."""
    card_fingerprint: Mapped[str | None] = mapped_column(String(255))
    """Stripe's fingerprint of the card that paid: the same card has the same fingerprint in every
    organization, so an operator is told when a card tied to fraud pays for another one."""
    early_fraud_warning_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """When Radar first sent an early fraud warning for the payment, by Stripe's clock. The payment then
    never counts towards a higher purchase limit, and holds its organization at the first tier."""
    fraud_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """When the overlay last recorded a dispute opening or an early fraud warning on the payment, by its
    own clock. An operator's override set before this time no longer raises the organization's limit.
    Stripe's times above can be earlier than an override set while the webhook was still on its way."""
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        Index("ix_nr_stripe_payments_org_created", "org_id", "created_at"),
        Index("ix_nr_stripe_payments_card_fingerprint", "card_fingerprint"),
    )


class NrNotification(BillingBase):
    """One mail owed, written in the transaction that caused it and sent later by the sweep.

    ``dedupe_key`` makes a cause write its row once however often it runs: a
    purchase's confirmation is keyed by its Checkout Session, a crossing by the
    ledger entry that crossed. Recipients are worked out when the mail is sent,
    so someone who opted out or left meanwhile is not written to.
    """

    __tablename__ = "nr_notifications"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    org_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("nr_orgs.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # When the sweep may try a row again after a failed send; ``None`` means it is due now.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(_in_list("kind", NOTIFICATION_KINDS), name="ck_nr_notifications_kind"),
        CheckConstraint(_in_list("state", NOTIFICATION_STATES), name="ck_nr_notifications_state"),
        Index("ix_nr_notifications_state_created", "state", "created_at"),
        Index("ix_nr_notifications_state_next_attempt", "state", "next_attempt_at"),
    )


class NrNotificationOptOut(BillingBase):
    """A person who does not want one kind of billing mail, for every organization they manage."""

    __tablename__ = "nr_notification_opt_outs"

    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    __table_args__ = (
        CheckConstraint(_in_list("kind", CUSTOMER_NOTIFICATION_KINDS), name="ck_nr_notification_opt_outs_kind"),
    )


class NrSignupGrant(BillingBase):
    """One address that has already received the signup grant, claimed by keyed hash.

    The claim outlives the account it was earned by: deleting an account deletes the core user
    row, and a re-signup on the same address founds a fresh organization that then finds this
    row and earns nothing. It is a keyed HMAC, not the address and not a bare hash, because the
    claim survives the deletion the deployment would otherwise honor while a bare hash of an
    email stays guessable by anyone who can read the table; ``organization_id`` records which
    founding claimed it, with no foreign key because that organization may be deleted too.
    """

    __tablename__ = "nr_signup_grants"

    # HMAC-SHA256 of the normalized (stored_address) signup address, keyed by
    # NORTHROUTER_SIGNUP_CLAIM_KEY.
    address_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
