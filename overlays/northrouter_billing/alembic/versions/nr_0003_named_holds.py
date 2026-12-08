"""Name each hold by the id the billing port gives it.

Revision ID: nr_0003_named_holds
Revises: nr_0002_free_tier
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0003_named_holds"
down_revision: str | None = "nr_0002_free_tier"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("nr_holds", sa.Column("hold_id", sa.String(length=255), nullable=True))
    # Partial, so the holds placed before names existed (NULL) do not collide.
    op.create_index(
        "uq_nr_holds_hold_id",
        "nr_holds",
        ["hold_id"],
        unique=True,
        sqlite_where=sa.text("hold_id IS NOT NULL"),
        postgresql_where=sa.text("hold_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_nr_holds_hold_id", table_name="nr_holds")
    with op.batch_alter_table("nr_holds") as batch_op:
        batch_op.drop_column("hold_id")
