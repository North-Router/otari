"""merge upstream sync 2026-12-18

Revision ID: 50ae4620a506
Revises: 393bf87fe4fb, d7c4e9a2b613
Create Date: 2026-12-18 02:05:39.842922

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "50ae4620a506"
down_revision: Union[str, Sequence[str], None] = ("393bf87fe4fb", "d7c4e9a2b613")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
