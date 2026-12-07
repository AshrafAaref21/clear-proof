from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from app.models.requirements import RequirementDocumentType


class DocumentUploadFields(BaseModel):
    document_type: RequirementDocumentType
    custom_type_label: str | None = None

    @model_validator(mode="after")
    def validate_custom_label(self) -> "DocumentUploadFields":
        if self.document_type == RequirementDocumentType.OTHER:
            if self.custom_type_label is None or not self.custom_type_label.strip():
                raise ValueError("other requires a custom label")
            label = self.custom_type_label.strip()
            if len(label) > 255 or len(label.casefold()) > 255:
                raise ValueError("custom label is too long")
        elif self.custom_type_label is not None:
            raise ValueError("custom label is only allowed for other")
        return self


class DocumentVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    document_id: UUID
    version_number: int
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    page_count: int | None
    uploaded_by_user_id: UUID
    created_at: datetime
    status: str
    archived_at: datetime | None


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    vendor_id: UUID
    document_type: RequirementDocumentType
    custom_type_label: str | None
    created_at: datetime
    current_version: DocumentVersionResponse | None


class DocumentVersionPageResponse(BaseModel):
    items: list[DocumentVersionResponse]
    next_cursor: str | None


class UploadResponse(BaseModel):
    document_id: UUID
    version_id: UUID
    status: Literal["uploaded"]
