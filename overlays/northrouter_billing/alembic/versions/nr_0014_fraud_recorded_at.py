"""Fraud recorded at: when the overlay recorded a payment's dispute or early fraud warning, by its own clock.

An operator's override is compared with this time, not with Stripe's time for the dispute or
warning, so an override set after Stripe flagged a payment but before the webhook arrived is
still set aside.

Revision ID: nr_0014_fraud_recorded_at
Revises: nr_0013_fraud_alerts
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0014_fraud_recorded_at"
down_revision: str | None = "nr_0013_fraud_alerts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("nr_stripe_payments", sa.Column("fraud_recorded_at", sa.DateTime(timezone=True), nullable=True))
    # When each flag was recorded is not known for rows written before this column: use the later
    # of Stripe's two times, as the comparison did before.
    op.execute(
        "UPDATE nr_stripe_payments SET fraud_recorded_at = dispute_opened_at WHERE dispute_opened_at IS NOT NULL"
    )
    op.execute(
        "UPDATE nr_stripe_payments SET fraud_recorded_at = early_fraud_warning_at "
        "WHERE early_fraud_warning_at IS NOT NULL "
        "AND (fraud_recorded_at IS NULL OR early_fraud_warning_at > fraud_recorded_at)"
    )


def downgrade() -> None:
    op.drop_column("nr_stripe_payments", "fraud_recorded_at")
