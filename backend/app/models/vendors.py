from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    and_,
    func,
    text,
)
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.vendor_contacts import VendorContact
    from app.models.vendor_requirement_assignments import VendorRequirementAssignment


class Vendor(Base):
    __tablename__ = "vendors"
    __table_args__ = (
        CheckConstraint("length(btrim(name)) > 0", name="ck_vendors_name_nonempty"),
        CheckConstraint(
            "length(btrim(normalized_name)) > 0",
            name="ck_vendors_normalized_name_nonempty",
        ),
        UniqueConstraint("organization_id", "id", name="uq_vendors_organization_id_id"),
        UniqueConstraint(
            "organization_id",
            "normalized_name",
            name="uq_vendors_organization_normalized_name",
        ),
        Index(
            "uq_vendors_organization_external_reference",
            "organization_id",
            "external_reference",
            unique=True,
            postgresql_where=text("external_reference IS NOT NULL"),
        ),
        Index("ix_vendors_organization_created_id", "organization_id", "created_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("organizations.id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    legal_name: Mapped[str | None] = mapped_column(String(255))
    website: Mapped[str | None] = mapped_column(String(2048))
    external_reference: Mapped[str | None] = mapped_column(String(255))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contacts: Mapped[list["VendorContact"]] = relationship(
        "VendorContact", back_populates="vendor", lazy="raise"
    )
    assignments: Mapped[list["VendorRequirementAssignment"]] = relationship(
        "VendorRequirementAssignment",
        back_populates="vendor",
        primaryjoin=lambda: and_(
            Vendor.id
            == foreign(Base.metadata.tables["vendor_requirement_assignments"].c.vendor_id),
            Vendor.organization_id
            == Base.metadata.tables["vendor_requirement_assignments"].c.organization_id,
        ),
        foreign_keys=lambda: [Base.metadata.tables["vendor_requirement_assignments"].c.vendor_id],
        lazy="raise",
    )
