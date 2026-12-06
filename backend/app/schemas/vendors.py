from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class VendorCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=255)
    legal_name: str | None = Field(default=None, max_length=255)
    website: HttpUrl | None = None
    external_reference: str | None = Field(default=None, max_length=255)
    notes: str | None = None


class VendorUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    legal_name: str | None = Field(default=None, max_length=255)
    website: HttpUrl | None = None
    external_reference: str | None = Field(default=None, max_length=255)
    notes: str | None = None


class VendorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    name: str
    legal_name: str | None
    website: str | None
    external_reference: str | None
    notes: str | None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None


class VendorPageResponse(BaseModel):
    items: list[VendorResponse]
    next_cursor: str | None
