"""Credit purchases per organization: off for every organization until an operator allows them.

Revision ID: nr_0007_purchase_access
Revises: nr_0006_notifications
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0007_purchase_access"
down_revision: str | None = "nr_0006_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("nr_orgs", sa.Column("purchases_allowed", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("nr_orgs", "purchases_allowed")
