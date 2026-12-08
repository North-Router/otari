"""merge upstream sync 2026-12-08

Revision ID: 6abb4538d3b3
Revises: c2e9a4b71f38, d03c29d37c9e
Create Date: 2026-12-08 09:30:32.382026

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "6abb4538d3b3"
down_revision: Union[str, Sequence[str], None] = ("c2e9a4b71f38", "d03c29d37c9e")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
