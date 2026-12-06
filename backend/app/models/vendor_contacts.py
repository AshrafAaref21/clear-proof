from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    from app.models.vendors import Vendor


class VendorContact(Base):
    __tablename__ = "vendor_contacts"
    __table_args__ = (
        CheckConstraint("length(btrim(first_name)) > 0", name="ck_vendor_contacts_first_name"),
        CheckConstraint("length(btrim(last_name)) > 0", name="ck_vendor_contacts_last_name"),
        CheckConstraint(
            "(email IS NOT NULL AND length(btrim(email)) > 0) "
            "OR (phone IS NOT NULL AND length(btrim(phone)) > 0)",
            name="ck_vendor_contacts_reachability",
        ),
        ForeignKeyConstraint(
            ["organization_id", "vendor_id"],
            ["vendors.organization_id", "vendors.id"],
            name="fk_vendor_contacts_organization_vendor",
        ),
        Index(
            "uq_vendor_contacts_one_active_primary",
            "organization_id",
            "vendor_id",
            unique=True,
            postgresql_where=text("is_primary AND deactivated_at IS NULL"),
        ),
        Index(
            "ix_vendor_contacts_organization_vendor_created_id",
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
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320))
    phone: Mapped[str | None] = mapped_column(String(50))
    job_title: Mapped[str | None] = mapped_column(String(100))
    is_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vendor: Mapped["Vendor"] = relationship("Vendor", back_populates="contacts", lazy="raise")
