from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    and_,
    func,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.vendor_requirement_assignments import VendorRequirementAssignment


class RequirementDocumentType(StrEnum):
    CERTIFICATE_OF_INSURANCE = "certificate_of_insurance"
    SECURITY_CERTIFICATION = "security_certification"
    BUSINESS_LICENSE = "business_license"
    TAX_FORM = "tax_form"
    PRIVACY_POLICY = "privacy_policy"
    DATA_PROCESSING_AGREEMENT = "data_processing_agreement"
    SECURITY_QUESTIONNAIRE = "security_questionnaire"
    FINANCIAL_STATEMENT = "financial_statement"
    CONTRACT = "contract"
    OTHER = "other"


class Requirement(Base):
    __tablename__ = "requirements"
    __table_args__ = (
        CheckConstraint(
            "length(btrim(normalized_name)) > 0",
            name="ck_requirements_normalized_name_nonempty",
        ),
        CheckConstraint(
            "current_revision_number > 0",
            name="ck_requirements_current_revision_positive",
        ),
        ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_requirements_organization",
        ),
        ForeignKeyConstraint(
            ["organization_id", "id", "current_revision_number"],
            [
                "requirement_revisions.organization_id",
                "requirement_revisions.requirement_id",
                "requirement_revisions.revision_number",
            ],
            name="fk_requirements_current_revision",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint("organization_id", "id", name="uq_requirements_organization_id_id"),
        UniqueConstraint(
            "organization_id",
            "normalized_name",
            name="uq_requirements_org_normalized_name",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    current_revision_number: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1")
    )
    is_active: Mapped[bool] = mapped_column(nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    revisions: Mapped[list["RequirementRevision"]] = relationship(
        "RequirementRevision",
        back_populates="requirement",
        foreign_keys=lambda: [
            RequirementRevision.organization_id,
            RequirementRevision.requirement_id,
        ],
        lazy="raise",
    )
    current_revision: Mapped["RequirementRevision"] = relationship(
        "RequirementRevision",
        primaryjoin=lambda: (
            (Requirement.organization_id == RequirementRevision.organization_id)
            & (Requirement.id == RequirementRevision.requirement_id)
            & (Requirement.current_revision_number == RequirementRevision.revision_number)
        ),
        foreign_keys=lambda: [
            Requirement.organization_id,
            Requirement.id,
            Requirement.current_revision_number,
        ],
        viewonly=True,
        uselist=False,
        lazy="raise",
    )
    assignments: Mapped[list["VendorRequirementAssignment"]] = relationship(
        "VendorRequirementAssignment",
        back_populates="requirement",
        primaryjoin=lambda: and_(
            Requirement.id
            == foreign(Base.metadata.tables["vendor_requirement_assignments"].c.requirement_id),
            Requirement.organization_id
            == Base.metadata.tables["vendor_requirement_assignments"].c.organization_id,
        ),
        foreign_keys=lambda: [
            Base.metadata.tables["vendor_requirement_assignments"].c.requirement_id
        ],
        lazy="raise",
    )


class RequirementRevision(Base):
    __tablename__ = "requirement_revisions"
    __table_args__ = (
        CheckConstraint("revision_number > 0", name="ck_requirement_revisions_number_positive"),
        CheckConstraint("length(btrim(name)) > 0", name="ck_requirement_revisions_name_nonempty"),
        CheckConstraint(
            "length(btrim(description)) > 0",
            name="ck_requirement_revisions_description_nonempty",
        ),
        ForeignKeyConstraint(
            ["organization_id", "requirement_id"],
            ["requirements.organization_id", "requirements.id"],
            name="fk_requirement_revisions_organization_requirement",
        ),
        UniqueConstraint(
            "organization_id", "id", name="uq_requirement_revisions_organization_id_id"
        ),
        UniqueConstraint(
            "organization_id",
            "requirement_id",
            "revision_number",
            name="uq_requirement_revisions_org_requirement_number",
        ),
        UniqueConstraint(
            "organization_id",
            "requirement_id",
            "id",
            name="uq_requirement_revisions_org_requirement_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    requirement_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    revision_number: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(String(2000), nullable=False)
    document_type: Mapped[RequirementDocumentType] = mapped_column(
        SAEnum(
            RequirementDocumentType,
            name="ck_requirement_revisions_document_type",
            native_enum=False,
            create_constraint=True,
            values_callable=lambda enum_type: [document_type.value for document_type in enum_type],
        ),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    requirement: Mapped[Requirement] = relationship(
        "Requirement",
        back_populates="revisions",
        foreign_keys=lambda: [
            RequirementRevision.organization_id,
            RequirementRevision.requirement_id,
        ],
        lazy="raise",
    )
    assignments: Mapped[list["VendorRequirementAssignment"]] = relationship(
        "VendorRequirementAssignment",
        back_populates="requirement_revision",
        primaryjoin=lambda: and_(
            RequirementRevision.id
            == foreign(
                Base.metadata.tables["vendor_requirement_assignments"].c.requirement_revision_id
            ),
            RequirementRevision.organization_id
            == Base.metadata.tables["vendor_requirement_assignments"].c.organization_id,
            RequirementRevision.requirement_id
            == Base.metadata.tables["vendor_requirement_assignments"].c.requirement_id,
        ),
        foreign_keys=lambda: [
            Base.metadata.tables["vendor_requirement_assignments"].c.requirement_revision_id
        ],
        lazy="raise",
    )
