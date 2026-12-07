"""create tenant-scoped document outbox

Revision ID: f8c9d0e1f2a3
Revises: f7b8c9d0e1f2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f8c9d0e1f2a3"
down_revision: str | Sequence[str] | None = "f7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "document_outbox",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("document_version_id", sa.Uuid(), nullable=False),
        sa.Column("temporary_key", sa.String(512), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("finalized_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "document_version_id"],
            ["document_versions.organization_id", "document_versions.id"],
            name="fk_document_outbox_organization_version",
        ),
        sa.CheckConstraint("status IN ('pending', 'sent')", name="ck_document_outbox_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_document_outbox_attempts"),
        sa.CheckConstraint(
            "status = 'pending' OR finalized_at IS NOT NULL",
            name="ck_document_outbox_sent_after_finalization",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_document_outbox_organization_id_id"),
        sa.UniqueConstraint(
            "organization_id", "document_version_id", name="uq_document_outbox_version"
        ),
        sa.UniqueConstraint("organization_id", "temporary_key", name="uq_document_outbox_temp_key"),
    )
    op.create_index(
        "ix_document_outbox_pending",
        "document_outbox",
        ["organization_id", "next_attempt_at", "created_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.execute("GRANT SELECT, INSERT ON document_outbox TO clearproof_app")
    op.execute(
        "GRANT UPDATE (status, attempts, next_attempt_at, finalized_at) "
        "ON document_outbox TO clearproof_app"
    )
    op.execute("ALTER TABLE document_outbox ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE document_outbox FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY document_outbox_tenant_scope ON document_outbox
        FOR ALL TO clearproof_app
        USING (organization_id = nullif(current_setting('app.org_id', true), '')::uuid)
        WITH CHECK (organization_id = nullif(current_setting('app.org_id', true), '')::uuid)
        """)


def downgrade() -> None:
    op.execute("DROP POLICY document_outbox_tenant_scope ON document_outbox")
    op.execute("ALTER TABLE document_outbox NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE document_outbox DISABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON document_outbox FROM clearproof_app")
    op.drop_table("document_outbox")
