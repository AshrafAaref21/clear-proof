"""create tenant-scoped requirements and immutable revisions

Revision ID: f4b5c6d7e8f9
Revises: f3a4b5c6d7e8
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4b5c6d7e8f9"
down_revision: str | Sequence[str] | None = "f3a4b5c6d7e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCUMENT_TYPES = (
    "certificate_of_insurance",
    "security_certification",
    "business_license",
    "tax_form",
    "privacy_policy",
    "data_processing_agreement",
    "security_questionnaire",
    "financial_statement",
    "contract",
    "other",
)


def upgrade() -> None:
    op.create_table(
        "requirements",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column(
            "current_revision_number",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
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
            "length(btrim(normalized_name)) > 0",
            name="ck_requirements_normalized_name_nonempty",
        ),
        sa.CheckConstraint(
            "current_revision_number > 0",
            name="ck_requirements_current_revision_positive",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_requirements_organization",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_requirements_organization_id_id"),
        sa.UniqueConstraint(
            "organization_id",
            "normalized_name",
            name="uq_requirements_org_normalized_name",
        ),
    )
    op.create_table(
        "requirement_revisions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("requirement_id", sa.Uuid(), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=False),
        sa.Column(
            "document_type",
            sa.Enum(
                *DOCUMENT_TYPES,
                name="ck_requirement_revisions_document_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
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
        sa.CheckConstraint("revision_number > 0", name="ck_requirement_revisions_number_positive"),
        sa.CheckConstraint(
            "length(btrim(name)) > 0", name="ck_requirement_revisions_name_nonempty"
        ),
        sa.CheckConstraint(
            "length(btrim(description)) > 0",
            name="ck_requirement_revisions_description_nonempty",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "requirement_id"],
            ["requirements.organization_id", "requirements.id"],
            name="fk_requirement_revisions_organization_requirement",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_requirement_revisions_organization_id_id"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "requirement_id",
            "revision_number",
            name="uq_requirement_revisions_org_requirement_number",
        ),
    )
    op.create_foreign_key(
        "fk_requirements_current_revision",
        "requirements",
        "requirement_revisions",
        ["organization_id", "id", "current_revision_number"],
        ["organization_id", "requirement_id", "revision_number"],
        deferrable=True,
        initially="DEFERRED",
    )

    op.execute("GRANT SELECT, INSERT, UPDATE ON requirements TO clearproof_app")
    op.execute("GRANT SELECT, INSERT ON requirement_revisions TO clearproof_app")
    for table_name in ("requirements", "requirement_revisions"):
        op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY {table_name}_tenant_scope ON {table_name}
            FOR ALL TO clearproof_app
            USING (
                organization_id = nullif(current_setting('app.org_id', true), '')::uuid
            )
            WITH CHECK (
                organization_id = nullif(current_setting('app.org_id', true), '')::uuid
            )
            """)


def downgrade() -> None:
    for table_name in ("requirement_revisions", "requirements"):
        op.execute(f"DROP POLICY {table_name}_tenant_scope ON {table_name}")
        op.execute(f"ALTER TABLE {table_name} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON {table_name} FROM clearproof_app")
    op.drop_constraint("fk_requirements_current_revision", "requirements", type_="foreignkey")
    op.drop_table("requirement_revisions")
    op.drop_table("requirements")
