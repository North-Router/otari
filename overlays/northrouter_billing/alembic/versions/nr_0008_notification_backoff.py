"""Billing mail: retry a failed send with a growing delay, for up to 72 hours.

Revision ID: nr_0008_notification_backoff
Revises: nr_0007_purchase_access
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0008_notification_backoff"
down_revision: str | None = "nr_0007_purchase_access"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Rows pending at upgrade time keep NULL, so the next sweep tries them straight away.
    op.add_column("nr_notifications", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_nr_notifications_state_next_attempt", "nr_notifications", ["state", "next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_nr_notifications_state_next_attempt", table_name="nr_notifications")
    op.drop_column("nr_notifications", "next_attempt_at")
