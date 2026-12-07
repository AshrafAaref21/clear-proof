"""create tenant-scoped documents and versions

Revision ID: f7b8c9d0e1f2
Revises: f6a7b8c9d0e1
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7b8c9d0e1f2"
down_revision: str | Sequence[str] | None = "f6a7b8c9d0e1"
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
        "documents",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("vendor_id", sa.Uuid(), nullable=False),
        sa.Column(
            "document_type",
            sa.Enum(
                *DOCUMENT_TYPES,
                name="ck_documents_document_type",
                native_enum=False,
                create_constraint=True,
            ),
            nullable=False,
        ),
        sa.Column("custom_type_label", sa.String(255)),
        sa.Column("normalized_custom_type_label", sa.String(255)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(document_type = 'other' AND custom_type_label IS NOT NULL "
            "AND length(btrim(custom_type_label)) > 0 "
            "AND custom_type_label = btrim(custom_type_label) "
            "AND normalized_custom_type_label IS NOT NULL "
            "AND length(btrim(normalized_custom_type_label)) > 0) OR "
            "(document_type <> 'other' AND custom_type_label IS NULL "
            "AND normalized_custom_type_label IS NULL)",
            name="ck_documents_custom_type_label",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_documents_organization_vendor",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_documents_organization_id_id"),
    )
    op.create_index(
        "uq_documents_standard_slot",
        "documents",
        ["organization_id", "vendor_id", "document_type"],
        unique=True,
        postgresql_where=sa.text("document_type <> 'other'"),
    )
    op.create_index(
        "uq_documents_other_slot",
        "documents",
        ["organization_id", "vendor_id", "normalized_custom_type_label"],
        unique=True,
        postgresql_where=sa.text("document_type = 'other'"),
    )
    op.create_table(
        "document_versions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.String(512), nullable=False),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(255), nullable=False),
        sa.Column("byte_size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("page_count", sa.Integer()),
        sa.Column("uploaded_by_user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "status",
            sa.String(32),
            server_default=sa.text("'uploaded'"),
            nullable=False,
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("version_number > 0", name="ck_document_versions_number_positive"),
        sa.CheckConstraint("byte_size > 0", name="ck_document_versions_byte_size_positive"),
        sa.CheckConstraint(
            "page_count IS NULL OR page_count > 0",
            name="ck_document_versions_page_count_positive",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "document_id"],
            ["documents.organization_id", "documents.id"],
            name="fk_document_versions_organization_document",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "uploaded_by_user_id"],
            ["memberships.organization_id", "memberships.user_id"],
            name="fk_document_versions_organization_uploader",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id", name="uq_document_versions_organization_id_id"
        ),
        sa.UniqueConstraint(
            "organization_id",
            "document_id",
            "version_number",
            name="uq_document_versions_org_document_number",
        ),
    )
    op.create_index(
        "ix_document_versions_org_sha256",
        "document_versions",
        ["organization_id", "sha256"],
    )
    op.execute("GRANT SELECT, INSERT ON documents, document_versions TO clearproof_app")
    op.execute("GRANT UPDATE (id) ON documents TO clearproof_app")
    op.execute("GRANT UPDATE (status, archived_at) ON document_versions TO clearproof_app")
    op.execute("""
        CREATE FUNCTION reject_document_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'documents are immutable';
        END;
        $$
        """)
    op.execute("""
        CREATE TRIGGER documents_immutable BEFORE UPDATE ON documents
        FOR EACH ROW EXECUTE FUNCTION reject_document_update()
        """)
    for table_name in ("documents", "document_versions"):
        op.execute(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY")
        op.execute(f"""
            CREATE POLICY {table_name}_tenant_scope ON {table_name}
            FOR ALL TO clearproof_app
            USING (organization_id = nullif(current_setting('app.org_id', true), '')::uuid)
            WITH CHECK (organization_id = nullif(current_setting('app.org_id', true), '')::uuid)
            """)


def downgrade() -> None:
    for table_name in ("document_versions", "documents"):
        op.execute(f"DROP POLICY {table_name}_tenant_scope ON {table_name}")
        op.execute(f"ALTER TABLE {table_name} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table_name} DISABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON {table_name} FROM clearproof_app")
        op.drop_table(table_name)
    op.execute("DROP FUNCTION reject_document_update()")
