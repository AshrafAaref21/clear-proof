"""allow authenticated invitation email lookup

Revision ID: d4e5f6a7b8c9
Revises: c3d2e4f6a8b0
Create Date: 2026-12-03 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | Sequence[str] | None = "c3d2e4f6a8b0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP POLICY invitations_tenant_scope ON invitations")
    op.execute("""
        CREATE POLICY invitations_tenant_scope ON invitations
        FOR ALL TO clearproof_app
        USING (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        WITH CHECK (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
    """)
    op.execute("""
        CREATE POLICY invitations_recipient_lookup ON invitations
        FOR SELECT TO clearproof_app
        USING (
            email = (
                SELECT users.email
                FROM users
                WHERE users.id = nullif(current_setting('app.user_id', true), '')::uuid
            )
        )
    """)


def downgrade() -> None:
    op.execute("DROP POLICY invitations_recipient_lookup ON invitations")
    op.execute("DROP POLICY invitations_tenant_scope ON invitations")
    op.execute("""
        CREATE POLICY invitations_tenant_scope ON invitations
        FOR ALL TO clearproof_app
        USING (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        WITH CHECK (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
    """)
