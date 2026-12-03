"""Allow authenticated users to resolve their own membership before tenant RLS context.

Revision ID: 4a9410893f98
Revises: edc5f2128a2e
Create Date: 2026-12-03 16:34:30.487135

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4a9410893f98"
down_revision: str | Sequence[str] | None = "edc5f2128a2e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE POLICY memberships_self_read ON memberships
        FOR SELECT TO clearproof_app
        USING (
            user_id = nullif(current_setting('app.user_id', true), '')::uuid
        )
        """)


def downgrade() -> None:
    op.execute("DROP POLICY memberships_self_read ON memberships")
