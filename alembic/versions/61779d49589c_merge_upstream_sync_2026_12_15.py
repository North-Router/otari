"""merge upstream sync 2026-12-15

Revision ID: 61779d49589c
Revises: 4cab837a5d71, b8e2d4f6a1c3
Create Date: 2026-12-15 02:11:53.361059

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '61779d49589c'
down_revision: Union[str, Sequence[str], None] = ('4cab837a5d71', 'b8e2d4f6a1c3')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
