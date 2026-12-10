"""Stripe purchases: customers, checkouts, received events, and credited payments.

Revision ID: nr_0005_stripe
Revises: nr_0004_cad_fx
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0005_stripe"
down_revision: str | None = "nr_0004_cad_fx"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(18, 6)


def upgrade() -> None:
    op.create_table(
        "nr_stripe_customers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("livemode", sa.Boolean(), nullable=False),
        sa.Column("stripe_customer_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["nr_orgs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("org_id", "livemode", name="uq_nr_stripe_customers_org_mode"),
        sa.UniqueConstraint("stripe_customer_id"),
    )
    op.create_table(
        "nr_stripe_checkouts",
        sa.Column("session_id", sa.String(length=255), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("client_key", sa.String(length=128), nullable=False),
        sa.Column("credits", _MONEY, nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("livemode", sa.Boolean(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fulfilled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["org_id"], ["nr_orgs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id"),
        sa.UniqueConstraint("org_id", "user_id", "client_key", name="uq_nr_stripe_checkouts_client_key"),
    )
    op.create_index("ix_nr_stripe_checkouts_org_created", "nr_stripe_checkouts", ["org_id", "created_at"])
    op.create_index("ix_nr_stripe_checkouts_user_created", "nr_stripe_checkouts", ["user_id", "created_at"])
    op.create_table(
        "nr_stripe_events",
        sa.Column("event_id", sa.String(length=255), nullable=False),
        sa.Column("type", sa.String(length=128), nullable=False),
        sa.Column("livemode", sa.Boolean(), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("object_id", sa.String(length=255), nullable=True),
        sa.Column("detail", sa.String(length=500), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("outcome IN ('applied', 'ignored', 'failed')", name="ck_nr_stripe_events_outcome"),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_table(
        "nr_stripe_payments",
        sa.Column("checkout_session_id", sa.String(length=255), nullable=False),
        sa.Column("payment_intent_id", sa.String(length=255), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("purchaser_user_id", sa.Uuid(), nullable=True),
        sa.Column("credits_granted", _MONEY, nullable=False),
        sa.Column("credits_reversed", _MONEY, nullable=False),
        sa.Column("amount_total_minor", sa.BigInteger(), nullable=False),
        sa.Column("amount_subtotal_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("livemode", sa.Boolean(), nullable=False),
        sa.Column("disputed", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["org_id"], ["nr_orgs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("checkout_session_id"),
        sa.UniqueConstraint("payment_intent_id"),
    )
    op.create_index("ix_nr_stripe_payments_org_created", "nr_stripe_payments", ["org_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_nr_stripe_payments_org_created", table_name="nr_stripe_payments")
    op.drop_table("nr_stripe_payments")
    op.drop_table("nr_stripe_events")
    op.drop_index("ix_nr_stripe_checkouts_user_created", table_name="nr_stripe_checkouts")
    op.drop_index("ix_nr_stripe_checkouts_org_created", table_name="nr_stripe_checkouts")
    op.drop_table("nr_stripe_checkouts")
    op.drop_table("nr_stripe_customers")
