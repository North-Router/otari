"""merge upstream sync 2026-12-07

Revision ID: d03c29d37c9e
Revises: 3f0fa63fb6d7, 5c4bf4675aaf
Create Date: 2026-12-07 02:01:35.754286

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd03c29d37c9e'
down_revision: Union[str, Sequence[str], None] = ('3f0fa63fb6d7', '5c4bf4675aaf')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
