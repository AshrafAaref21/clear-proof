from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    Uuid,
    and_,
    func,
    text,
)
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.requirements import Requirement, RequirementRevision
    from app.models.vendors import Vendor


class VendorRequirementAssignment(Base):
    __tablename__ = "vendor_requirement_assignments"
    __table_args__ = (
        CheckConstraint(
            "(deactivated_at IS NULL AND deactivated_by_user_id IS NULL) "
            "OR (deactivated_at IS NOT NULL AND deactivated_by_user_id IS NOT NULL)",
            name="ck_vendor_requirement_assignments_deactivation_actor",
        ),
        ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_vendor_requirement_assignments_organization_vendor",
        ),
        ForeignKeyConstraint(
            ["organization_id", "requirement_id"],
            ["requirements.organization_id", "requirements.id"],
            name="fk_vendor_requirement_assignments_organization_requirement",
        ),
        ForeignKeyConstraint(
            ["organization_id", "requirement_id", "requirement_revision_id"],
            [
                "requirement_revisions.organization_id",
                "requirement_revisions.requirement_id",
                "requirement_revisions.id",
            ],
            name="fk_vendor_requirement_assignments_requirement_revision",
        ),
        ForeignKeyConstraint(
            ["deactivated_by_user_id"],
            ["users.id"],
            name="fk_vendor_requirement_assignments_deactivated_by_user",
        ),
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_vendor_requirement_assignments_organization_id_id",
        ),
        Index(
            "uq_vendor_requirement_assignments_active",
            "organization_id",
            "vendor_id",
            "requirement_id",
            unique=True,
            postgresql_where=text("deactivated_at IS NULL"),
        ),
        Index(
            "ix_vendor_requirement_assignments_org_vendor_created_id",
            "organization_id",
            "vendor_id",
            "created_at",
            "id",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    vendor_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    requirement_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    requirement_revision_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deactivated_by_user_id: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    vendor: Mapped["Vendor"] = relationship(
        "Vendor",
        back_populates="assignments",
        primaryjoin=lambda: and_(
            foreign(VendorRequirementAssignment.vendor_id) == Base.metadata.tables["vendors"].c.id,
            VendorRequirementAssignment.organization_id
            == Base.metadata.tables["vendors"].c.organization_id,
        ),
        foreign_keys=lambda: [VendorRequirementAssignment.vendor_id],
        lazy="raise",
    )
    requirement: Mapped["Requirement"] = relationship(
        "Requirement",
        back_populates="assignments",
        primaryjoin=lambda: and_(
            foreign(VendorRequirementAssignment.requirement_id)
            == Base.metadata.tables["requirements"].c.id,
            VendorRequirementAssignment.organization_id
            == Base.metadata.tables["requirements"].c.organization_id,
        ),
        foreign_keys=lambda: [VendorRequirementAssignment.requirement_id],
        lazy="raise",
    )
    requirement_revision: Mapped["RequirementRevision"] = relationship(
        "RequirementRevision",
        back_populates="assignments",
        primaryjoin=lambda: and_(
            foreign(VendorRequirementAssignment.requirement_revision_id)
            == Base.metadata.tables["requirement_revisions"].c.id,
            VendorRequirementAssignment.organization_id
            == Base.metadata.tables["requirement_revisions"].c.organization_id,
            VendorRequirementAssignment.requirement_id
            == Base.metadata.tables["requirement_revisions"].c.requirement_id,
        ),
        foreign_keys=lambda: [VendorRequirementAssignment.requirement_revision_id],
        lazy="raise",
    )
