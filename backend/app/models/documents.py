from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.requirements import RequirementDocumentType


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "(document_type = 'other' AND custom_type_label IS NOT NULL "
            "AND length(btrim(custom_type_label)) > 0 "
            "AND custom_type_label = btrim(custom_type_label) "
            "AND normalized_custom_type_label IS NOT NULL "
            "AND length(btrim(normalized_custom_type_label)) > 0) OR "
            "(document_type <> 'other' AND custom_type_label IS NULL "
            "AND normalized_custom_type_label IS NULL)",
            name="ck_documents_custom_type_label",
        ),
        ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_documents_organization_vendor",
        ),
        UniqueConstraint("organization_id", "id", name="uq_documents_organization_id_id"),
        Index(
            "uq_documents_standard_slot",
            "organization_id",
            "vendor_id",
            "document_type",
            unique=True,
            postgresql_where=text("document_type <> 'other'"),
        ),
        Index(
            "uq_documents_other_slot",
            "organization_id",
            "vendor_id",
            "normalized_custom_type_label",
            unique=True,
            postgresql_where=text("document_type = 'other'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_type: Mapped[RequirementDocumentType] = mapped_column(
        SAEnum(
            RequirementDocumentType,
            name="ck_documents_document_type",
            native_enum=False,
            create_constraint=True,
            values_callable=lambda enum_type: [document_type.value for document_type in enum_type],
        ),
        nullable=False,
    )
    custom_type_label: Mapped[str | None] = mapped_column(String(255))
    normalized_custom_type_label: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class DocumentVersion(Base):
    __tablename__ = "document_versions"
    __table_args__ = (
        CheckConstraint("version_number > 0", name="ck_document_versions_number_positive"),
        CheckConstraint("byte_size > 0", name="ck_document_versions_byte_size_positive"),
        CheckConstraint(
            "page_count IS NULL OR page_count > 0",
            name="ck_document_versions_page_count_positive",
        ),
        ForeignKeyConstraint(
            ["organization_id", "document_id"],
            ["documents.organization_id", "documents.id"],
            name="fk_document_versions_organization_document",
        ),
        ForeignKeyConstraint(
            ["organization_id", "uploaded_by_user_id"],
            ["memberships.organization_id", "memberships.user_id"],
            name="fk_document_versions_organization_uploader",
        ),
        UniqueConstraint("organization_id", "id", name="uq_document_versions_organization_id_id"),
        UniqueConstraint(
            "organization_id",
            "document_id",
            "version_number",
            name="uq_document_versions_org_document_number",
        ),
        Index("ix_document_versions_org_sha256", "organization_id", "sha256"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False)
    byte_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)
    uploaded_by_user_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'uploaded'")
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
