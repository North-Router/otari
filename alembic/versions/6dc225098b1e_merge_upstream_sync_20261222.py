"""merge upstream sync 20261222

Revision ID: 6dc225098b1e
Revises: 4d226ba6ee0f, b4d6f8a0c2e3
Create Date: 2026-12-22 12:21:06.338608

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "6dc225098b1e"
down_revision: Union[str, Sequence[str], None] = ("4d226ba6ee0f", "b4d6f8a0c2e3")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
