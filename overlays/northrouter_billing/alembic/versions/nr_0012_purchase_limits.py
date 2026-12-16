"""Purchase limits: operator overrides on nr_orgs, their history, and when a payment was first disputed.

Revision ID: nr_0012_purchase_limits
Revises: nr_0011_remeter_legacy_usd
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0012_purchase_limits"
down_revision: str | None = "nr_0011_remeter_legacy_usd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(18, 6)


def upgrade() -> None:
    op.add_column("nr_orgs", sa.Column("purchase_limit_tier", sa.Integer(), nullable=True))
    op.add_column("nr_orgs", sa.Column("purchase_limit_per_purchase", _MONEY, nullable=True))
    op.add_column("nr_orgs", sa.Column("purchase_limit_window", _MONEY, nullable=True))
    op.add_column("nr_orgs", sa.Column("purchase_limit_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "nr_purchase_limit_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("tier", sa.Integer(), nullable=True),
        sa.Column("per_purchase", _MONEY, nullable=True),
        sa.Column("window", _MONEY, nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("principal", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("action IN ('set', 'removed')", name="ck_nr_purchase_limit_events_action"),
        sa.ForeignKeyConstraint(["org_id"], ["nr_orgs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_nr_purchase_limit_events_org_created", "nr_purchase_limit_events", ["org_id", "created_at"])
    op.add_column("nr_stripe_payments", sa.Column("dispute_opened_at", sa.DateTime(timezone=True), nullable=True))
    # A dispute already lost is still marked. One already won cleared the flag and cannot be told apart.
    op.execute("UPDATE nr_stripe_payments SET dispute_opened_at = updated_at WHERE disputed")


def downgrade() -> None:
    op.drop_column("nr_stripe_payments", "dispute_opened_at")
    op.drop_index("ix_nr_purchase_limit_events_org_created", table_name="nr_purchase_limit_events")
    op.drop_table("nr_purchase_limit_events")
    op.drop_column("nr_orgs", "purchase_limit_expires_at")
    op.drop_column("nr_orgs", "purchase_limit_window")
    op.drop_column("nr_orgs", "purchase_limit_per_purchase")
    op.drop_column("nr_orgs", "purchase_limit_tier")
