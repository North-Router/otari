"""merge upstream sync 2026-12-12

Revision ID: 4cab837a5d71
Revises: e18e927a0e67, f3c7a81d4e52
Create Date: 2026-12-12 08:51:58.840878

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "4cab837a5d71"
down_revision: Union[str, Sequence[str], None] = ("e18e927a0e67", "f3c7a81d4e52")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
