from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.organizations import MembershipRole


class OrganizationResponse(BaseModel):
    id: UUID
    name: str
    domain: str
    created_at: datetime
    updated_at: datetime


class OrganizationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    domain: str = Field(min_length=1, max_length=253)
    first_admin_email: EmailStr


class OrganizationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)


class OrganizationMemberResponse(BaseModel):
    user_id: UUID
    email: str
    first_name: str
    last_name: str
    role: MembershipRole
    is_active: bool
    can_archive: bool


class OrganizationMemberUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: MembershipRole
    is_active: bool
    can_archive: bool


class OrganizationMemberUpdateResponse(BaseModel):
    user_id: UUID
    role: MembershipRole
    is_active: bool
    can_archive: bool


class OrganizationMemberPageResponse(BaseModel):
    items: list[OrganizationMemberResponse]
    next_cursor: str | None


class InvitationIssueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr


class InvitationResponse(BaseModel):
    id: UUID
    email: str
    expires_at: datetime
    accepted_at: datetime | None
    cancelled_at: datetime | None


class InvitationAcceptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1)


class InvitationAcceptResponse(BaseModel):
    organization_id: UUID
