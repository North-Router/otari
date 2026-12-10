"""merge upstream sync 2026-12-10

Revision ID: e18e927a0e67
Revises: 6abb4538d3b3, c011c1568412
Create Date: 2026-12-10 11:10:18.788409

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "e18e927a0e67"
down_revision: Union[str, Sequence[str], None] = ("6abb4538d3b3", "c011c1568412")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
