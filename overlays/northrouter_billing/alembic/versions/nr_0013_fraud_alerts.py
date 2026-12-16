"""Fraud alerts: the card that paid for each purchase, and when Radar warned about it.

Revision ID: nr_0013_fraud_alerts
Revises: nr_0012_purchase_limits
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0013_fraud_alerts"
down_revision: str | None = "nr_0012_purchase_limits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("nr_stripe_payments", sa.Column("card_fingerprint", sa.String(length=255), nullable=True))
    op.add_column("nr_stripe_payments", sa.Column("early_fraud_warning_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_nr_stripe_payments_card_fingerprint", "nr_stripe_payments", ["card_fingerprint"])


def downgrade() -> None:
    op.drop_index("ix_nr_stripe_payments_card_fingerprint", table_name="nr_stripe_payments")
    op.drop_column("nr_stripe_payments", "early_fraud_warning_at")
    op.drop_column("nr_stripe_payments", "card_fingerprint")
