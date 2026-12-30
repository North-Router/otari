"""merge upstream sync 2026-12-30

Revision ID: 31dfb7dcbc79
Revises: 302cca69a3d8, b6e1d4f8a2c7
Create Date: 2026-12-30 07:52:59.889395

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '31dfb7dcbc79'
down_revision: Union[str, Sequence[str], None] = ('302cca69a3d8', 'b6e1d4f8a2c7')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
