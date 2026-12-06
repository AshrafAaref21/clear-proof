from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.requirements import RequirementRevisionResponse


class AssignmentCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_ids: list[UUID] = Field(min_length=1)

    @model_validator(mode="after")
    def require_unique_requirement_ids(self) -> "AssignmentCreateRequest":
        if len(set(self.requirement_ids)) != len(self.requirement_ids):
            raise ValueError("requirement_ids must not contain duplicates")
        return self


class VendorRequirementAssignmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    organization_id: UUID
    vendor_id: UUID
    requirement_id: UUID
    requirement_revision_id: UUID
    requirement_revision: RequirementRevisionResponse


class AssignmentSetResponse(BaseModel):
    items: list[VendorRequirementAssignmentResponse]
