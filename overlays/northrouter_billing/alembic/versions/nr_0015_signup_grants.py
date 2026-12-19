"""Signup grant claims: one hashed address per signup grant, surviving account deletion.

Revision ID: nr_0015_signup_grants
Revises: nr_0014_fraud_recorded_at
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0015_signup_grants"
down_revision: str | None = "nr_0014_fraud_recorded_at"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "nr_signup_grants",
        sa.Column("address_hash", sa.String(length=64), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("address_hash"),
    )


def downgrade() -> None:
    op.drop_table("nr_signup_grants")
