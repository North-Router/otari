"""Credit purchases open across the board: every organization may self-fund on Stripe.

Flips the ``purchases_allowed`` default from off to on and opens every existing
organization. The per-organization switch stays: an operator can still stop one
organization's purchases with ``PUT /nr/billing/orgs/{org}/purchases``.

The upgrade reopens every stopped organization along with the never-allowed ones: the
flag cannot tell a deliberate stop from the old default. Re-stop any organization stopped
on purpose right after the migration; the same holds for a re-upgrade after a downgrade.

Revision ID: nr_0016_open_purchases
Revises: nr_0015_signup_grants
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "nr_0016_open_purchases"
down_revision: str | None = "nr_0015_signup_grants"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("nr_orgs") as batch_op:
        batch_op.alter_column(
            "purchases_allowed", existing_type=sa.Boolean(), server_default=sa.true(), existing_nullable=False
        )
    result = op.get_bind().execute(
        sa.text("UPDATE nr_orgs SET purchases_allowed = true WHERE purchases_allowed = false")
    )
    print(f"opened credit purchases on {result.rowcount} organizations")


def downgrade() -> None:
    # Only the default returns: the migration cannot know which organizations an operator
    # had stopped before it ran, so no row is set back to false.
    with op.batch_alter_table("nr_orgs") as batch_op:
        batch_op.alter_column(
            "purchases_allowed", existing_type=sa.Boolean(), server_default=sa.false(), existing_nullable=False
        )
