"""M1 migration foundation

Revision ID: 61ca31528d99
Revises:
Create Date: 2026-12-02 12:58:54.059035

"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "61ca31528d99"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
