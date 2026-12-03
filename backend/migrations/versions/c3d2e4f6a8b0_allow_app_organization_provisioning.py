"""allow app organization provisioning

Revision ID: c3d2e4f6a8b0
Revises: 4a9410893f98
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3d2e4f6a8b0"
down_revision: str | Sequence[str] | None = "4a9410893f98"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT INSERT ON organizations, memberships TO clearproof_app")


def downgrade() -> None:
    op.execute("REVOKE INSERT ON organizations, memberships FROM clearproof_app")
