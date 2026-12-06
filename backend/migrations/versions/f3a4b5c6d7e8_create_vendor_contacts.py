"""create tenant-scoped vendor contacts

Revision ID: f3a4b5c6d7e8
Revises: f2a3b4c5d6e7
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3a4b5c6d7e8"
down_revision: str | Sequence[str] | None = "f2a3b4c5d6e7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "vendor_contacts",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("vendor_id", sa.Uuid(), nullable=False),
        sa.Column("first_name", sa.String(length=100), nullable=False),
        sa.Column("last_name", sa.String(length=100), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=True),
        sa.Column("phone", sa.String(length=50), nullable=True),
        sa.Column("job_title", sa.String(length=100), nullable=True),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.text("false"), nullable=False),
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
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("length(btrim(first_name)) > 0", name="ck_vendor_contacts_first_name"),
        sa.CheckConstraint("length(btrim(last_name)) > 0", name="ck_vendor_contacts_last_name"),
        sa.CheckConstraint(
            "(email IS NOT NULL AND length(btrim(email)) > 0) "
            "OR (phone IS NOT NULL AND length(btrim(phone)) > 0)",
            name="ck_vendor_contacts_reachability",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_vendor_contacts_organization_vendor",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_vendor_contacts_one_active_primary",
        "vendor_contacts",
        ["organization_id", "vendor_id"],
        unique=True,
        postgresql_where=sa.text("is_primary AND deactivated_at IS NULL"),
    )
    op.create_index(
        "ix_vendor_contacts_organization_vendor_created_id",
        "vendor_contacts",
        ["organization_id", "vendor_id", "created_at", "id"],
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON vendor_contacts TO clearproof_app")
    op.execute("ALTER TABLE vendor_contacts ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendor_contacts FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY vendor_contacts_tenant_scope ON vendor_contacts
        FOR ALL TO clearproof_app
        USING (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        WITH CHECK (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
    """)


def downgrade() -> None:
    op.execute("DROP POLICY vendor_contacts_tenant_scope ON vendor_contacts")
    op.execute("ALTER TABLE vendor_contacts NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendor_contacts DISABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON vendor_contacts FROM clearproof_app")
    op.drop_table("vendor_contacts")
