"""create tenant-scoped vendors

Revision ID: f2a3b4c5d6e7
Revises: e5f6a7b8c9d0
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2a3b4c5d6e7"
down_revision: str | Sequence[str] | None = "e5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vendors",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("legal_name", sa.String(length=255), nullable=True),
        sa.Column("website", sa.String(length=2048), nullable=True),
        sa.Column("external_reference", sa.String(length=255), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(btrim(name)) > 0", name="ck_vendors_name_nonempty"),
        sa.CheckConstraint(
            "length(btrim(normalized_name)) > 0",
            name="ck_vendors_normalized_name_nonempty",
        ),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_vendors_organization_id_id"),
        sa.UniqueConstraint(
            "organization_id",
            "normalized_name",
            name="uq_vendors_organization_normalized_name",
        ),
    )
    op.create_index(
        "uq_vendors_organization_external_reference",
        "vendors",
        ["organization_id", "external_reference"],
        unique=True,
        postgresql_where=sa.text("external_reference IS NOT NULL"),
    )
    op.create_index(
        "ix_vendors_organization_created_id",
        "vendors",
        ["organization_id", "created_at", "id"],
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON vendors TO clearproof_app")
    op.execute("ALTER TABLE vendors ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendors FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY vendors_tenant_scope ON vendors
        FOR ALL TO clearproof_app
        USING (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        WITH CHECK (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
    """)


def downgrade() -> None:
    op.execute("DROP POLICY vendors_tenant_scope ON vendors")
    op.execute("ALTER TABLE vendors NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendors DISABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON vendors FROM clearproof_app")
    op.drop_table("vendors")
