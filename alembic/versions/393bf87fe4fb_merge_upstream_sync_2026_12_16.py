"""merge upstream sync 2026-12-16

Revision ID: 393bf87fe4fb
Revises: 61779d49589c, e6c8a0b2d4f7
Create Date: 2026-12-16 11:42:33.887580

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "393bf87fe4fb"
down_revision: Union[str, Sequence[str], None] = ("61779d49589c", "e6c8a0b2d4f7")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
