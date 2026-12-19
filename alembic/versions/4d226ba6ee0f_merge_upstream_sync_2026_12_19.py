"""merge upstream sync 2026-12-19

Revision ID: 4d226ba6ee0f
Revises: 50ae4620a506, d3a7c9e1f5b2
Create Date: 2026-12-19 02:04:19.035864

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "4d226ba6ee0f"
down_revision: Union[str, Sequence[str], None] = ("50ae4620a506", "d3a7c9e1f5b2")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
