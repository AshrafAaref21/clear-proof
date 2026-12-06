from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from fastapi.responses import JSONResponse

from app.api.dependencies import AuthenticatedContext, require_action
from app.core.errors import ApiProblem
from app.core.pagination import InvalidCursor
from app.core.policy import Action
from app.schemas.assignments import (
    AssignmentCreateRequest,
    AssignmentSetResponse,
    VendorRequirementAssignmentResponse,
)
from app.schemas.audit import AuditEventPageResponse, AuditEventResponse
from app.schemas.vendor_contacts import (
    VendorContactCreateRequest,
    VendorContactPageResponse,
    VendorContactResponse,
    VendorContactUpdateRequest,
)
from app.schemas.vendors import (
    VendorCreateRequest,
    VendorPageResponse,
    VendorResponse,
    VendorUpdateRequest,
)
from app.services.assignments import (
    AssignmentInactive,
    AssignmentRequirementInactive,
    AssignmentRequirementNotFound,
    AssignmentService,
    AssignmentVendorArchived,
)
from app.services.audit import AuditService
from app.services.idempotency import IdempotencyKeyConflict
from app.services.vendor_contacts import (
    VendorContactDeactivated,
    VendorContactNameRequired,
    VendorContactReachabilityRequired,
    VendorContactService,
    VendorContactVendorArchived,
)
from app.services.vendors import (
    VendorArchived,
    VendorConflict,
    VendorNameRequired,
    VendorService,
)

router = APIRouter(tags=["vendors"])


@router.post("/vendors", status_code=201, response_model=VendorResponse)
async def create_vendor(
    payload: VendorCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_MANAGE))],
) -> VendorResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorService(context.session)
    request_payload = payload.model_dump(mode="json")
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendors.create",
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
        vendor = await service.create_vendor(
            context.principal,
            name=payload.name,
            legal_name=payload.legal_name,
            website=str(payload.website) if payload.website is not None else None,
            external_reference=payload.external_reference,
            notes=payload.notes,
        )
    except VendorNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-vendor",
            title="Vendor name is required",
        ) from error
    except VendorConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate-vendor",
            title="Vendor already exists",
        ) from error

    response = VendorResponse.model_validate(vendor)
    service.store_idempotency_response(
        context.principal,
        action="vendors.create",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=201,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.post(
    "/vendors/{vendor_id}/assignments",
    response_model=AssignmentSetResponse,
)
async def assign_requirements(
    vendor_id: UUID,
    payload: AssignmentCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.ASSIGNMENTS_MANAGE))],
) -> AssignmentSetResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = AssignmentService(context.session)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        "requirement_ids": [str(requirement_id) for requirement_id in payload.requirement_ids],
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="assignments.create",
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
        assignment_set = await service.assign_requirements(
            context.principal,
            vendor_id,
            requirement_ids=payload.requirement_ids,
        )
    except AssignmentVendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Archived vendors cannot receive assignments",
        ) from error
    except AssignmentRequirementNotFound as error:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:requirement-not-found",
            title="Requirement not found",
        ) from error
    except AssignmentRequirementInactive as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:requirement-inactive",
            title="Inactive requirements cannot be assigned",
        ) from error

    if assignment_set is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    response = AssignmentSetResponse(
        items=[
            VendorRequirementAssignmentResponse.model_validate(assignment)
            for assignment in assignment_set.items
        ]
    )
    response_body = response.model_dump(mode="json")
    service.store_idempotency_response(
        context.principal,
        action="assignments.create",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response_body,
    )
    return response


@router.delete(
    "/vendors/{vendor_id}/assignments/{assignment_id}",
    status_code=204,
)
async def unassign_requirement(
    vendor_id: UUID,
    assignment_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.ASSIGNMENTS_MANAGE))],
) -> Response:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = AssignmentService(context.session)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        "assignment_id": str(assignment_id),
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="assignments.unassign",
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
        return Response(status_code=replay.status_code)

    assignment = await service.unassign_requirement(
        context.principal,
        vendor_id,
        assignment_id,
    )
    if assignment is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:assignment-not-found",
            title="Assignment not found",
        )

    service.store_idempotency_response(
        context.principal,
        action="assignments.unassign",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=204,
        response_body={},
    )
    return Response(status_code=204)


@router.post(
    "/vendors/{vendor_id}/assignments/{assignment_id}/apply-latest",
    response_model=VendorRequirementAssignmentResponse,
)
async def apply_latest_requirement_revision(
    vendor_id: UUID,
    assignment_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[
        AuthenticatedContext,
        Depends(require_action(Action.ASSIGNMENTS_REVISION_APPLY)),
    ],
) -> VendorRequirementAssignmentResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = AssignmentService(context.session)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        "assignment_id": str(assignment_id),
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="assignments.apply-latest",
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
        assignment = await service.apply_latest_revision(
            context.principal,
            vendor_id,
            assignment_id,
        )
    except AssignmentVendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Archived vendors cannot have assignments updated",
        ) from error
    except AssignmentInactive as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:assignment-inactive",
            title="Inactive assignments cannot be updated",
        ) from error

    if assignment is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:assignment-not-found",
            title="Assignment not found",
        )

    response = VendorRequirementAssignmentResponse.model_validate(assignment)
    service.store_idempotency_response(
        context.principal,
        action="assignments.apply-latest",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.patch("/vendors/{vendor_id}", response_model=VendorResponse)
async def update_vendor(
    vendor_id: UUID,
    payload: VendorUpdateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_MANAGE))],
) -> VendorResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorService(context.session)
    changes = payload.model_dump(mode="json", exclude_unset=True)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        **changes,
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendors.update",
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
        return JSONResponse(status_code=replay.status_code, content=replay.response_body)

    try:
        vendor = await service.update_vendor(
            context.principal,
            vendor_id,
            changes=changes,
        )
    except VendorNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-vendor",
            title="Vendor name is required",
        ) from error
    except VendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Archived vendors cannot be updated",
        ) from error
    except VendorConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate-vendor",
            title="Vendor already exists",
        ) from error

    if vendor is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    response = VendorResponse.model_validate(vendor)
    service.store_idempotency_response(
        context.principal,
        action="vendors.update",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.post("/vendors/{vendor_id}/archive", response_model=VendorResponse)
async def archive_vendor(
    vendor_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_ARCHIVE))],
) -> VendorResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorService(context.session)
    request_payload: dict[str, object] = {"vendor_id": str(vendor_id)}
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendors.archive",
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
        return JSONResponse(status_code=replay.status_code, content=replay.response_body)

    vendor = await service.archive_vendor(context.principal, vendor_id)
    if vendor is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    response = VendorResponse.model_validate(vendor)
    service.store_idempotency_response(
        context.principal,
        action="vendors.archive",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.post("/vendors/{vendor_id}/restore", response_model=VendorResponse)
async def restore_vendor(
    vendor_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_ARCHIVE))],
) -> VendorResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorService(context.session)
    request_payload: dict[str, object] = {"vendor_id": str(vendor_id)}
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendors.restore",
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
        return JSONResponse(status_code=replay.status_code, content=replay.response_body)

    vendor = await service.restore_vendor(context.principal, vendor_id)
    if vendor is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    response = VendorResponse.model_validate(vendor)
    service.store_idempotency_response(
        context.principal,
        action="vendors.restore",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.get("/vendors/{vendor_id}/contacts", response_model=VendorContactPageResponse)
async def list_vendor_contacts(
    vendor_id: UUID,
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_VIEW))],
    include_deactivated: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
) -> VendorContactPageResponse:
    service = VendorContactService(context.session)
    try:
        page = await service.list_for_vendor(
            context.principal,
            vendor_id,
            limit=limit,
            cursor=cursor,
            include_deactivated=include_deactivated,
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
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )
    return VendorContactPageResponse(
        items=[VendorContactResponse.model_validate(contact) for contact in page.items],
        next_cursor=page.next_cursor,
    )


@router.post(
    "/vendors/{vendor_id}/contacts",
    status_code=201,
    response_model=VendorContactResponse,
)
async def create_vendor_contact(
    vendor_id: UUID,
    payload: VendorContactCreateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_MANAGE))],
) -> VendorContactResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorContactService(context.session)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        **payload.model_dump(mode="json"),
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendor_contacts.create",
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
        contact = await service.create_contact(
            context.principal,
            vendor_id,
            first_name=payload.first_name,
            last_name=payload.last_name,
            email=str(payload.email) if payload.email is not None else None,
            phone=payload.phone,
            job_title=payload.job_title,
            is_primary=payload.is_primary,
        )
    except VendorContactNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-vendor-contact",
            title="Contact name is required",
        ) from error
    except VendorContactReachabilityRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:contact-reachability-required",
            title="A contact email or phone is required",
        ) from error
    except VendorContactVendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Contacts cannot be added to archived vendors",
        ) from error

    if contact is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    response = VendorContactResponse.model_validate(contact)
    service.store_idempotency_response(
        context.principal,
        action="vendor_contacts.create",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=201,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.patch(
    "/vendors/{vendor_id}/contacts/{contact_id}",
    response_model=VendorContactResponse,
)
async def update_vendor_contact(
    vendor_id: UUID,
    contact_id: UUID,
    payload: VendorContactUpdateRequest,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_MANAGE))],
) -> VendorContactResponse | JSONResponse:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorContactService(context.session)
    changes = payload.model_dump(mode="json", exclude_unset=True)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        "contact_id": str(contact_id),
        **changes,
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendor_contacts.update",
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
        contact = await service.update_contact(
            context.principal,
            vendor_id,
            contact_id,
            changes=changes,
        )
    except VendorContactNameRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-vendor-contact",
            title="Contact name is required",
        ) from error
    except VendorContactReachabilityRequired as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:contact-reachability-required",
            title="A contact email or phone is required",
        ) from error
    except VendorContactDeactivated as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-contact-deactivated",
            title="Deactivated contacts cannot be updated",
        ) from error
    except VendorContactVendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Contacts cannot be changed on archived vendors",
        ) from error

    if contact is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-contact-not-found",
            title="Vendor contact not found",
        )

    response = VendorContactResponse.model_validate(contact)
    service.store_idempotency_response(
        context.principal,
        action="vendor_contacts.update",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=200,
        response_body=response.model_dump(mode="json"),
    )
    return response


@router.delete("/vendors/{vendor_id}/contacts/{contact_id}", status_code=204)
async def deactivate_vendor_contact(
    vendor_id: UUID,
    contact_id: UUID,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_MANAGE))],
) -> Response:
    if not idempotency_key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )

    service = VendorContactService(context.session)
    request_payload: dict[str, object] = {
        "vendor_id": str(vendor_id),
        "contact_id": str(contact_id),
    }
    try:
        replay = await service.get_idempotency_replay(
            context.principal,
            action="vendor_contacts.deactivate",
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
        return Response(status_code=replay.status_code)

    try:
        contact = await service.deactivate_contact(context.principal, vendor_id, contact_id)
    except VendorContactVendorArchived as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Contacts cannot be changed on archived vendors",
        ) from error

    if contact is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-contact-not-found",
            title="Vendor contact not found",
        )

    service.store_idempotency_response(
        context.principal,
        action="vendor_contacts.deactivate",
        idempotency_key=idempotency_key,
        payload=request_payload,
        status_code=204,
        response_body={},
    )
    return Response(status_code=204)


@router.get("/vendors", response_model=VendorPageResponse)
async def list_vendors(
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_VIEW))],
    query: Annotated[str | None, Query(alias="q")] = None,
    include_archived: bool = False,
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
) -> VendorPageResponse:
    service = VendorService(context.session)
    try:
        page = await service.list_vendors(
            context.principal,
            query=query,
            include_archived=include_archived,
            limit=limit,
            cursor=cursor,
        )
    except InvalidCursor as error:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-cursor",
            title="Invalid pagination cursor",
        ) from error

    return VendorPageResponse(
        items=[VendorResponse.model_validate(vendor) for vendor in page.items],
        next_cursor=page.next_cursor,
    )


@router.get("/vendors/{vendor_id}", response_model=VendorResponse)
async def get_vendor(
    vendor_id: UUID,
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.VENDORS_VIEW))],
) -> VendorResponse:
    service = VendorService(context.session)
    vendor = await service.get_vendor(context.principal, vendor_id)
    if vendor is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )
    return VendorResponse.model_validate(vendor)


@router.get(
    "/vendors/{vendor_id}/activity",
    response_model=AuditEventPageResponse,
)
async def list_vendor_activity(
    vendor_id: UUID,
    context: Annotated[AuthenticatedContext, Depends(require_action(Action.AUDIT_READ))],
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
) -> AuditEventPageResponse:
    vendor_service = VendorService(context.session)
    vendor = await vendor_service.get_vendor(context.principal, vendor_id)
    if vendor is None:
        raise ApiProblem(
            status=404,
            type="urn:clearproof:problem:vendor-not-found",
            title="Vendor not found",
        )

    audit_service = AuditService(context.session)
    try:
        page = await audit_service.list_for_principal(
            context.principal,
            limit=limit,
            cursor=cursor,
            resource_type="vendor",
            resource_id=vendor_id,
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
