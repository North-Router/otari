"""merge upstream sync 2026-12-29

Revision ID: 302cca69a3d8
Revises: 6dc225098b1e, ea33948b600a
Create Date: 2026-12-29 02:05:08.717904

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "302cca69a3d8"
down_revision: Union[str, Sequence[str], None] = ("6dc225098b1e", "ea33948b600a")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
