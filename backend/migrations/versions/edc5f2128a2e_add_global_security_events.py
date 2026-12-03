"""Add global security events.

Revision ID: edc5f2128a2e
Revises: 6822dc7cf41e
Create Date: 2026-12-02 19:09:05.467366

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "edc5f2128a2e"
down_revision: str | Sequence[str] | None = "6822dc7cf41e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "security_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("actor_type", sa.String(length=16), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=100), nullable=False),
        sa.Column("resource_type", sa.String(length=100), nullable=True),
        sa.Column("resource_id", sa.Uuid(), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "metadata",
            sa.dialects.postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "actor_type IN ('user', 'system')",
            name="ck_security_events_actor_type",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_security_events_occurred_id",
        "security_events",
        ["occurred_at", "id"],
    )
    op.execute("GRANT INSERT ON security_events TO clearproof_app")
    op.execute("""
        CREATE FUNCTION clearproof_reject_security_event_mutation() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'security_events are append-only'
                USING ERRCODE = '42501';
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER security_events_append_only
        BEFORE UPDATE OR DELETE ON security_events
        FOR EACH ROW EXECUTE FUNCTION clearproof_reject_security_event_mutation()
        """)


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP TRIGGER security_events_append_only ON security_events")
    op.execute("DROP FUNCTION clearproof_reject_security_event_mutation()")
    op.execute("REVOKE ALL ON security_events FROM clearproof_app")
    op.drop_index("ix_security_events_occurred_id", table_name="security_events")
    op.drop_table("security_events")
