from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import JSONResponse

from app.api.dependencies import AuthenticatedContext, require_action
from app.core.errors import ApiProblem
from app.core.pagination import InvalidCursor
from app.core.policy import Action
from app.schemas.requirements import (
    RequirementCreateRequest,
    RequirementPageResponse,
    RequirementResponse,
    RequirementRevisionResponse,
    RequirementUpdateRequest,
)
from app.services.idempotency import IdempotencyKeyConflict
from app.services.requirements import (
    RequirementConflict,
    RequirementDescriptionRequired,
    RequirementNameRequired,
    RequirementService,
    RequirementUpdateInvalid,
)

router = APIRouter(tags=["requirements"])


@router.post("/requirements", status_code=201, response_model=RequirementResponse)
async def create_requirement(
    payload: RequirementCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.REQUIREMENTS_MANAGE))],
) -> RequirementResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = RequirementService(context.session)
    request_payload = payload.model_dump(mode="json")
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="requirements.create",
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
        return JSONResponse(
            status_code=replay.status_code,
            content=replay.response_body,
        )

    try:
        created = await service.create_requirement(
            context.principal,
            name=payload.name,
            description=payload.description,
            document_type=payload.document_type,
            is_active=payload.is_active,
        )
    except RequirementNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-requirement",
            title="Requirement name is required",
        ) from error
    except RequirementDescriptionRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-requirement",
            title="Requirement description is required",
        ) from error
    except RequirementConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate-requirement",
            title="Requirement already exists",
        ) from error

    response = RequirementResponse(
        id=created.requirement.id,
        organization_id=created.requirement.organization_id,
        is_active=created.requirement.is_active,
        current_revision_number=created.requirement.current_revision_number,
        current_revision=RequirementRevisionResponse.model_validate(created.revision),
        created_at=created.requirement.created_at,
        updated_at=created.requirement.updated_at,
    )
    service.store_idempotency_response(
        context.principal,
        action="requirements.create",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=201,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.patch("/requirements/{requirement_id}", response_model=RequirementResponse)
async def update_requirement(
    requirement_id: UUID,
    payload: RequirementUpdateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.REQUIREMENTS_MANAGE))],
) -> RequirementResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = RequirementService(context.session)
    changes = payload.model_dump(mode="json", exclude_unset=True)
    request_payload: dict[str, object] = {
        "requirement_id": str(requirement_id),
        **changes,
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="requirements.update",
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
        return JSONResponse(
            status_code=replay.status_code,
            content=replay.response_body,
        )

    try:
        updated = await service.update_requirement(
            context.principal,
            requirement_id,
            changes=changes,
        )
    except RequirementNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-requirement",
            title="Requirement name is required",
        ) from error
    except RequirementDescriptionRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-requirement",
            title="Requirement description is required",
        ) from error
    except RequirementUpdateInvalid as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-requirement",
            title="Requirement update is invalid",
        ) from error
    except RequirementConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate-requirement",
            title="Requirement already exists",
        ) from error

    if updated is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:requirement-not-found",
            title="Requirement not found",
        )

    response = RequirementResponse(
        id=updated.requirement.id,
        organization_id=updated.requirement.organization_id,
        is_active=updated.requirement.is_active,
        current_revision_number=updated.requirement.current_revision_number,
        current_revision=RequirementRevisionResponse.model_validate(updated.revision),
        created_at=updated.requirement.created_at,
        updated_at=updated.requirement.updated_at,
    )
    service.store_idempotency_response(
        context.principal,
        action="requirements.update",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.get("/requirements", response_model=RequirementPageResponse)
async def list_requirements(
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.REQUIREMENTS_VIEW))],
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
) -> RequirementPageResponse:
    service = RequirementService(context.session)
    try:
        page = await service.list_for_principal(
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

    return RequirementPageResponse(
        items=[RequirementResponse.model_validate(item) for item in page.items],
        next_cursor=page.next_cursor,
    )
