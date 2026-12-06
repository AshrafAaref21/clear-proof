import hashlib
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response

from app.api.dependencies import (
    AuthenticatedContext,
    get_authenticated_context,
    require_action,
)
from app.core.errors import ApiProblem
from app.core.pagination import InvalidCursor
from app.core.policy import Action, Principal
from app.integrations.email import EmailDeliveryError, EmailSender, get_email_sender
from app.models.organizations import MembershipRole
from app.schemas.organizations import (
    InvitationAcceptRequest,
    InvitationAcceptResponse,
    InvitationIssueRequest,
    InvitationResponse,
    OrganizationCreateRequest,
    OrganizationMemberPageResponse,
    OrganizationMemberResponse,
    OrganizationMemberUpdateRequest,
    OrganizationMemberUpdateResponse,
    OrganizationResponse,
    OrganizationUpdateRequest,
)
from app.services.organizations import (
    FirstAdminAlreadyAssigned,
    FirstAdminNotFound,
    IdempotencyKeyConflict,
    InvitationAlreadyAccepted,
    InvitationCancelled,
    InvitationEmailMismatch,
    InvitationExpired,
    InvitationNotPending,
    InvitedUserAlreadyMember,
    LastActiveAdminConflict,
    OrganizationDomainConflict,
    OrganizationNameConflict,
    OrganizationService,
    PendingInvitationConflict,
)

router = APIRouter(prefix="/orgs", tags=["organizations"])
invitations_router = APIRouter(prefix="/invitations", tags=["invitations"])


@router.post("/me/invitations", status_code=201, response_model=InvitationResponse)
async def issue_invitation(
    payload: InvitationIssueRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.INVITATIONS_MANAGE))
    ],
    email_sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> InvitationResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )
    service = OrganizationService(context.session)
    request_payload: dict[str, object] = {"email": str(payload.email)}
    try:
        replay = await service.get_idempotency_replay(
            principal=context.principal,
            action="invitation.issue",
            idempotency_key=idempotency_key,
            payload=request_payload,
        )
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error
    if replay is not None:
        return InvitationResponse(
            id=UUID(str(replay.response_body["id"])),
            email=str(replay.response_body["email"]),
            expires_at=datetime.fromisoformat(str(replay.response_body["expires_at"])),
            accepted_at=(
                datetime.fromisoformat(str(replay.response_body["accepted_at"]))
                if replay.response_body["accepted_at"] is not None
                else None
            ),
            cancelled_at=(
                datetime.fromisoformat(str(replay.response_body["cancelled_at"]))
                if replay.response_body["cancelled_at"] is not None
                else None
            ),
        )

    try:
        issued = await service.issue_invitation(
            context.principal,
            email=str(payload.email),
        )
    except PendingInvitationConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:pending-invitation-conflict",
            title="Pending invitation already exists",
        ) from error
    except InvitedUserAlreadyMember as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:user-already-member",
            title="User already belongs to an organization",
        ) from error

    invitation = issued.invitation
    response = InvitationResponse(
        id=invitation.id,
        email=invitation.email,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        cancelled_at=invitation.cancelled_at,
    )
    await service.store_idempotency_response(
        principal=context.principal,
        action="invitation.issue",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=201,
        response_body=response.model_dump(mode="json"),
    )
    try:
        await email_sender.send_invitation(invitation.email, issued.token)
    except EmailDeliveryError as error:
        raise ApiProblem(
            status=503,
            type="urn:clearproof:problem:email-unavailable",
            title="Email delivery temporarily unavailable",
        ) from error
    return response


@router.post(
    "/me/invitations/{invitation_id}/resend", response_model=InvitationResponse
)
async def resend_invitation(
    invitation_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.INVITATIONS_MANAGE))
    ],
    email_sender: Annotated[EmailSender, Depends(get_email_sender)],
) -> InvitationResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )
    service = OrganizationService(context.session)
    request_payload: dict[str, object] = {"invitation_id": str(invitation_id)}
    try:
        replay = await service.get_idempotency_replay(
            principal=context.principal,
            action="invitation.resend",
            idempotency_key=idempotency_key,
            payload=request_payload,
        )
        if replay is not None:
            return InvitationResponse.model_validate(replay.response_body)
        issued = await service.resend_invitation(
            context.principal, invitation_id=invitation_id
        )
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error
    except InvitationNotPending as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:invitation-not-pending",
            title="Invitation is not pending",
        ) from error
    if issued is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:invitation-not-found",
            title="Invitation not found",
        )
    invitation = issued.invitation
    response = InvitationResponse(
        id=invitation.id,
        email=invitation.email,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        cancelled_at=invitation.cancelled_at,
    )
    await service.store_idempotency_response(
        principal=context.principal,
        action="invitation.resend",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    try:
        await email_sender.send_invitation(invitation.email, issued.token)
    except EmailDeliveryError as error:
        raise ApiProblem(
            status=503,
            type="urn:clearproof:problem:email-unavailable",
            title="Email delivery temporarily unavailable",
        ) from error
    return response


@router.delete("/me/invitations/{invitation_id}", status_code=204)
async def cancel_invitation(
    invitation_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.INVITATIONS_MANAGE))
    ],
) -> Response:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )
    service = OrganizationService(context.session)
    request_payload: dict[str, object] = {"invitation_id": str(invitation_id)}
    try:
        replay = await service.get_idempotency_replay(
            principal=context.principal,
            action="invitation.cancel",
            idempotency_key=idempotency_key,
            payload=request_payload,
        )
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error
    if replay is not None:
        return Response(status_code=204)

    try:
        invitation = await service.cancel_invitation(
            context.principal,
            invitation_id=invitation_id,
        )
    except InvitationNotPending as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:invitation-not-pending",
            title="Invitation is not pending",
        ) from error

    if invitation is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:invitation-not-found",
            title="Invitation not found",
        )
    await service.store_idempotency_response(
        principal=context.principal,
        action="invitation.cancel",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=204,
        response_body={},
    )
    return Response(status_code=204)


@invitations_router.post("/accept", response_model=InvitationAcceptResponse)
async def accept_invitation(
    payload: InvitationAcceptRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(get_authenticated_context)],
) -> InvitationAcceptResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )
    service = OrganizationService(context.session)
    request_payload: dict[str, object] = {
        "token_hash": hashlib.sha256(payload.token.encode("ascii")).hexdigest()
    }
    try:
        replay = await service.get_idempotency_replay(
            principal=context.principal,
            action="invitation.accept",
            idempotency_key=idempotency_key,
            payload=request_payload,
        )
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error
    if replay is not None:
        return InvitationAcceptResponse(
            organization_id=UUID(str(replay.response_body["organization_id"]))
        )

    try:
        organization_id = await service.accept_invitation(
            context.principal,
            token=payload.token,
        )
    except InvitationEmailMismatch as error:
        raise ApiProblem(
            status=403,
            type="urn:clearproof:problem:invitation-email-mismatch",
            title="Invitation email does not match account",
        ) from error
    except InvitationAlreadyAccepted as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:invitation-already-accepted",
            title="Invitation already accepted",
        ) from error
    except InvitationCancelled as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:invitation-cancelled",
            title="Invitation cancelled",
        ) from error
    except InvitationExpired as error:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invitation-expired",
            title="Invitation expired",
        ) from error
    except InvitedUserAlreadyMember as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:user-already-member",
            title="User already belongs to an organization",
        ) from error

    if organization_id is None:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-invitation-token",
            title="Invalid invitation token",
        )
    response = InvitationAcceptResponse(organization_id=organization_id)
    await service.store_idempotency_response(
        principal=Principal(
            user_id=context.principal.user_id,
            is_platform_staff=context.principal.is_platform_staff,
            organization_id=organization_id,
            membership_role=context.principal.membership_role,
            membership_active=True,
            can_archive=context.principal.can_archive,
        ),
        action="invitation.accept",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.post("", status_code=201, response_model=OrganizationResponse)
async def create_organization(
    payload: OrganizationCreateRequest,
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.PLATFORM_ORG_CREATE))
    ],
) -> OrganizationResponse:
    try:
        organization = await OrganizationService(context.session).create_organization(
            context.principal,
            name=payload.name,
            domain=payload.domain,
            first_admin_email=str(payload.first_admin_email),
        )
    except OrganizationNameConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:organization-name-conflict",
            title="Organization name already in use",
        ) from error
    except OrganizationDomainConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:organization-domain-conflict",
            title="Organization domain already in use",
        ) from error
    except FirstAdminNotFound as error:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:first-admin-not-found",
            title="First admin account not found",
        ) from error
    except FirstAdminAlreadyAssigned as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:first-admin-already-assigned",
            title="First admin already belongs to an organization",
        ) from error

    return OrganizationResponse(
        id=organization.id,
        name=organization.name,
        domain=organization.domain,
        created_at=organization.created_at,
        updated_at=organization.updated_at,
    )


@router.get("/me", response_model=OrganizationResponse)
async def get_my_organization(
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.ORG_READ))],
) -> OrganizationResponse:
    service = OrganizationService(context.session)
    organization = await service.get_current_organization(context.principal)
    if organization is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:organization-not-found",
            title="Organization not found",
        )

    return OrganizationResponse(
        id=organization.id,
        name=organization.name,
        domain=organization.domain,
        created_at=organization.created_at,
        updated_at=organization.updated_at,
    )


@router.get("/me/members", response_model=OrganizationMemberPageResponse)
async def list_my_organization_members(
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.MEMBERS_VIEW))
    ],
    limit: int = Query(ge=1, le=100),
    cursor: str | None = None,
) -> OrganizationMemberPageResponse:
    service = OrganizationService(context.session)
    try:
        page = await service.list_current_organization_members(
            context.principal,
            limit=limit,
            cursor=cursor,
        )
    except InvalidCursor as error:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-cursor",
            title="Invalid pagination cursor",
        ) from error

    if page is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:organization-not-found",
            title="Organization not found",
        )

    return OrganizationMemberPageResponse(
        items=[
            OrganizationMemberResponse(
                user_id=item.user_id,
                email=item.email,
                first_name=item.first_name,
                last_name=item.last_name,
                role=item.role,
                is_active=item.is_active,
                can_archive=item.can_archive,
            )
            for item in page.items
        ],
        next_cursor=page.next_cursor,
    )


@router.patch(
    "/me/members/{user_id}",
    response_model=OrganizationMemberUpdateResponse,
)
async def update_organization_member(
    user_id: UUID,
    payload: OrganizationMemberUpdateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.MEMBERS_MANAGE))
    ],
) -> OrganizationMemberUpdateResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = OrganizationService(context.session)
    request_payload: dict[str, object] = payload.model_dump(mode="json")
    request_payload["user_id"] = str(user_id)
    try:
        replay = await service.get_idempotency_replay(
            principal=context.principal,
            action="membership.update",
            idempotency_key=idempotency_key,
            payload=request_payload,
        )
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error

    if replay is not None:
        response_body = replay.response_body
        return OrganizationMemberUpdateResponse(
            user_id=UUID(str(response_body["user_id"])),
            role=MembershipRole(str(response_body["role"])),
            is_active=bool(response_body["is_active"]),
            can_archive=bool(response_body["can_archive"]),
        )

    try:
        member = await service.update_membership(
            context.principal,
            user_id=user_id,
            role=payload.role,
            is_active=payload.is_active,
            can_archive=payload.can_archive,
        )
    except LastActiveAdminConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:last-active-admin",
            title="Cannot remove or demote the last active admin",
        ) from error

    if member is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:membership-not-found",
            title="Membership not found",
        )

    response = OrganizationMemberUpdateResponse(
        user_id=member.user_id,
        role=member.role,
        is_active=member.is_active,
        can_archive=member.can_archive,
    )
    await service.store_idempotency_response(
        principal=context.principal,
        action="membership.update",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.patch("/me", response_model=OrganizationResponse)
async def update_my_organization(
    payload: OrganizationUpdateRequest,
    context: Annotated[
        AuthenticatedContext, Depends(require_action(Action.ORG_UPDATE))
    ],
) -> OrganizationResponse:
    service = OrganizationService(context.session)
    try:
        organization = await service.update_current_organization_name(
            context.principal, payload.name
        )
    except OrganizationNameConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:organization-name-conflict",
            title="Organization name already in use",
        ) from error

    if organization is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:organization-not-found",
            title="Organization not found",
        )

    return OrganizationResponse(
        id=organization.id,
        name=organization.name,
        domain=organization.domain,
        created_at=organization.created_at,
        updated_at=organization.updated_at,
    )
