from datetime import datetime
from uuid import UUID

from sqlalchemy import (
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DocumentOutbox(Base):
    __tablename__ = "document_outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["organization_id", "document_version_id"],
            ["document_versions.organization_id", "document_versions.id"],
            name="fk_document_outbox_organization_version",
        ),
        UniqueConstraint("organization_id", "id", name="uq_document_outbox_organization_id_id"),
        UniqueConstraint(
            "organization_id", "document_version_id", name="uq_document_outbox_version"
        ),
        UniqueConstraint("organization_id", "temporary_key", name="uq_document_outbox_temp_key"),
        CheckConstraint("status IN ('pending', 'sent')", name="ck_document_outbox_status"),
        CheckConstraint("attempts >= 0", name="ck_document_outbox_attempts"),
        CheckConstraint(
            "status = 'pending' OR finalized_at IS NOT NULL",
            name="ck_document_outbox_sent_after_finalization",
        ),
        Index(
            "ix_document_outbox_pending",
            "organization_id",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("gen_random_uuid()")
    )
    organization_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_version_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    temporary_key: Mapped[str] = mapped_column(String(512), nullable=False)
    payload: Mapped[dict[str, str]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pending'")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
