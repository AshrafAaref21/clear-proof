from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import AuthenticatedContext, require_action
from app.core.errors import ApiProblem
from app.core.pagination import InvalidCursor
from app.core.policy import Action
from app.schemas.audit import AuditEventPageResponse, AuditEventResponse
from app.services.audit import AuditService

router = APIRouter(tags=["audit"])


@router.get("/audit-events", response_model=AuditEventPageResponse)
async def list_audit_events(
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.AUDIT_READ))],
    limit: int = Query(ge=1, le=100),
    cursor: str | None = None,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
    actor_id: UUID | None = None,
    action: str | None = None,
    from_time: Annotated[datetime | None, Query(alias="from")] = None,
    to_time: Annotated[datetime | None, Query(alias="to")] = None,
) -> AuditEventPageResponse:
    if (
        (from_time is not None and from_time.utcoffset() is None)
        or (to_time is not None and to_time.utcoffset() is None)
        or (from_time is not None and to_time is not None and from_time > to_time)
    ):
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-audit-filter",
            title="Invalid audit filter",
        )

    service = AuditService(context.session)
    try:
        page = await service.list_for_principal(
            context.principal,
            limit=limit,
            cursor=cursor,
            resource_type=resource_type,
            resource_id=resource_id,
            actor_id=actor_id,
            action=action,
            from_time=from_time,
            to_time=to_time,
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

    return AuditEventPageResponse(
        items=[AuditEventResponse.model_validate(event) for event in page.items],
        next_cursor=page.next_cursor,
    )
