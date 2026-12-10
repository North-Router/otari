"""Billing notifications: the outbox, opt-outs, and each organization's low-balance threshold.

Revision ID: nr_0006_notifications
Revises: nr_0005_stripe
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0006_notifications"
down_revision: str | None = "nr_0005_stripe"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MONEY = sa.Numeric(18, 6)
_KINDS = "kind IN ('credits_added', 'low_balance', 'credits_exhausted', 'operator_alert')"
_CUSTOMER_KINDS = "kind IN ('credits_added', 'low_balance', 'credits_exhausted')"


def upgrade() -> None:
    op.add_column("nr_orgs", sa.Column("low_balance_threshold", _MONEY, nullable=True))
    op.add_column("nr_orgs", sa.Column("low_balance_armed", sa.Boolean(), server_default=sa.true(), nullable=False))
    op.add_column("nr_orgs", sa.Column("exhausted_armed", sa.Boolean(), server_default=sa.true(), nullable=False))
    op.create_table(
        "nr_notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("org_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("dedupe_key", sa.String(length=255), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_KINDS, name="ck_nr_notifications_kind"),
        sa.CheckConstraint("state IN ('pending', 'sent', 'skipped', 'failed')", name="ck_nr_notifications_state"),
        sa.ForeignKeyConstraint(["org_id"], ["nr_orgs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("dedupe_key"),
    )
    op.create_index("ix_nr_notifications_state_created", "nr_notifications", ["state", "created_at"])
    op.create_table(
        "nr_notification_opt_outs",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(_CUSTOMER_KINDS, name="ck_nr_notification_opt_outs_kind"),
        sa.PrimaryKeyConstraint("user_id", "kind"),
    )


def downgrade() -> None:
    op.drop_table("nr_notification_opt_outs")
    op.drop_index("ix_nr_notifications_state_created", table_name="nr_notifications")
    op.drop_table("nr_notifications")
    op.drop_column("nr_orgs", "exhausted_armed")
    op.drop_column("nr_orgs", "low_balance_armed")
    op.drop_column("nr_orgs", "low_balance_threshold")
