"""create tenant-scoped vendor requirement assignments

Revision ID: f5c6d7e8f9a0
Revises: f4b5c6d7e8f9
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f5c6d7e8f9a0"
down_revision: str | Sequence[str] | None = "f4b5c6d7e8f9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_requirement_revisions_org_requirement_id",
        "requirement_revisions",
        ["organization_id", "requirement_id", "id"],
    )
    op.create_table(
        "vendor_requirement_assignments",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("vendor_id", sa.Uuid(), nullable=False),
        sa.Column("requirement_id", sa.Uuid(), nullable=False),
        sa.Column("requirement_revision_id", sa.Uuid(), nullable=False),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deactivated_by_user_id", sa.Uuid(), nullable=True),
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
        sa.CheckConstraint(
            "(deactivated_at IS NULL AND deactivated_by_user_id IS NULL) "
            "OR (deactivated_at IS NOT NULL AND deactivated_by_user_id IS NOT NULL)",
            name="ck_vendor_requirement_assignments_deactivation_actor",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_vendor_requirement_assignments_organization_vendor",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requirement_id"],
            ["requirements.organization_id", "requirements.id"],
            name="fk_vendor_requirement_assignments_organization_requirement",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requirement_id", "requirement_revision_id"],
            [
                "requirement_revisions.organization_id",
                "requirement_revisions.requirement_id",
                "requirement_revisions.id",
            ],
            name="fk_vendor_requirement_assignments_requirement_revision",
        ),
        sa.ForeignKeyConstraint(
            ["deactivated_by_user_id"],
            ["users.id"],
            name="fk_vendor_requirement_assignments_deactivated_by_user",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_vendor_requirement_assignments_organization_id_id",
        ),
    )
    op.create_index(
        "uq_vendor_requirement_assignments_active",
        "vendor_requirement_assignments",
        ["organization_id", "vendor_id", "requirement_id"],
        unique=True,
        postgresql_where=sa.text("deactivated_at IS NULL"),
    )
    op.create_index(
        "ix_vendor_requirement_assignments_org_vendor_created_id",
        "vendor_requirement_assignments",
        ["organization_id", "vendor_id", "created_at", "id"],
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON vendor_requirement_assignments TO clearproof_app")
    op.execute("ALTER TABLE vendor_requirement_assignments ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendor_requirement_assignments FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY vendor_requirement_assignments_tenant_scope
        ON vendor_requirement_assignments
        FOR ALL TO clearproof_app
        USING (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        WITH CHECK (
            organization_id = nullif(current_setting('app.org_id', true), '')::uuid
        )
        """)


def downgrade() -> None:
    op.execute(
        "DROP POLICY vendor_requirement_assignments_tenant_scope ON vendor_requirement_assignments"
    )
    op.execute("ALTER TABLE vendor_requirement_assignments NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE vendor_requirement_assignments DISABLE ROW LEVEL SECURITY")
    op.execute("REVOKE ALL ON vendor_requirement_assignments FROM clearproof_app")
    op.drop_table("vendor_requirement_assignments")
    op.drop_constraint(
        "uq_requirement_revisions_org_requirement_id",
        "requirement_revisions",
        type_="unique",
    )
