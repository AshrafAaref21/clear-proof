from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from app.api.dependencies import document_action
from app.api.document_dependencies import (
    DocumentServices,
    enforce_upload_rate_limit,
    get_document_services,
)
from app.api.document_multipart import (
    InvalidDocumentMultipart,
    parse_document_multipart,
)
from app.core.errors import ApiProblem
from app.core.pagination import InvalidCursor
from app.core.policy import Action, Principal
from app.documents.validation import UploadValidationError
from app.integrations.storage import StorageError
from app.models.requirements import RequirementDocumentType
from app.schemas.documents import (
    DocumentResponse,
    DocumentUploadFields,
    DocumentVersionPageResponse,
    UploadResponse,
)
from app.services.document_catalog import DocumentVendorArchived
from app.services.document_intake import (
    DuplicateDocumentConflict,
    IntakeDocumentConflict,
    IntakeDocumentUnavailable,
    IntakeVendorUnavailable,
)
from app.services.document_versions import (
    ArchivedDocumentVersion,
    DocumentDownload,
    DocumentDownloadUnavailable,
    DocumentIdempotencyKeyRequired,
    DocumentPermissionDenied,
    DocumentVersionNotFound,
)
from app.services.idempotency import (
    IdempotencyKeyConflict,
    IdempotencyKeyTooLong,
    validate_idempotency_key_length,
)

router = APIRouter(tags=["documents"])

_FILE_FIELD = {"type": "string", "format": "binary"}
_CONFIRM_FIELD = {"type": "boolean", "default": False}
_INITIAL_UPLOAD_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file", "document_type"],
                    "properties": {
                        "file": _FILE_FIELD,
                        "document_type": {
                            "type": "string",
                            "enum": [
                                document_type.value for document_type in RequirementDocumentType
                            ],
                        },
                        "custom_type_label": {"type": "string", "maxLength": 255},
                        "confirm_duplicate": _CONFIRM_FIELD,
                    },
                }
            }
        },
    }
}
_REPLACEMENT_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {
                        "file": _FILE_FIELD,
                        "confirm_duplicate": _CONFIRM_FIELD,
                    },
                }
            }
        },
    }
}


@contextmanager
def _document_problems() -> Iterator[None]:
    try:
        yield
    except (DocumentVersionNotFound, IntakeDocumentUnavailable) as error:
        raise ApiProblem(
            status=404, type="urn:clearproof:problem:not-found", title="Not found"
        ) from error
    except DocumentPermissionDenied as error:
        raise ApiProblem(
            status=403, type="urn:clearproof:problem:forbidden", title="Forbidden"
        ) from error
    except (DocumentVendorArchived, IntakeVendorUnavailable) as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:vendor-archived",
            title="Vendor is archived",
        ) from error
    except IntakeDocumentConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:document-slot-exists",
            title="Document slot already exists",
            detail="Use the document replacement endpoint.",
            extensions={"document_id": str(error.document_id)},
        ) from error
    except DuplicateDocumentConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:duplicate-document",
            title="Duplicate document",
            detail="Retry with confirm_duplicate=true and a new idempotency key.",
            extensions={
                "confirm_duplicate": True,
                "existing_versions": [
                    {
                        "document_id": str(item.document_id),
                        "version_id": str(item.version_id),
                    }
                    for item in error.duplicates
                ],
            },
        ) from error
    except IdempotencyKeyConflict as error:
        raise ApiProblem(
            status=409,
            type="urn:clearproof:problem:idempotency-key-conflict",
            title="Idempotency key reused with a different payload",
        ) from error
    except IdempotencyKeyTooLong as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-request",
            title="Request validation failed",
        ) from error
    except DocumentIdempotencyKeyRequired as error:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        ) from error
    except UploadValidationError as error:
        raise ApiProblem(
            status=error.status_code,
            type="urn:clearproof:problem:invalid-document",
            title="Document validation failed",
            detail=str(error),
        ) from error
    except InvalidCursor as error:
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:invalid-cursor",
            title="Invalid pagination cursor",
        ) from error
    except DocumentDownloadUnavailable as error:
        raise ApiProblem(
            status=503,
            type="urn:clearproof:problem:document-unavailable",
            title="Document temporarily unavailable",
        ) from error
    except (StorageError, OSError, BotoCoreError, ClientError) as error:
        raise ApiProblem(
            status=503,
            type="urn:clearproof:problem:storage-unavailable",
            title="Document storage temporarily unavailable",
        ) from error
    except InvalidDocumentMultipart as error:
        raise ApiProblem(
            status=422,
            type="urn:clearproof:problem:invalid-request",
            title="Request validation failed",
        ) from error


def _idempotency_key(key: str | None) -> str:
    if key is None or not key.strip():
        raise ApiProblem(
            status=400,
            type="urn:clearproof:problem:missing-idempotency-key",
            title="Idempotency-Key required",
        )
    validate_idempotency_key_length(key)
    return key


def _confirm_duplicate(value: str | None) -> bool:
    if value is None or value.lower() in {"false", "0"}:
        return False
    if value.lower() in {"true", "1"}:
        return True
    raise InvalidDocumentMultipart("Invalid duplicate confirmation")


class _DownloadResponse(StreamingResponse):
    def __init__(
        self,
        manager: AbstractAsyncContextManager[DocumentDownload],
        download: DocumentDownload,
    ) -> None:
        ascii_filename = download.original_filename.encode("ascii", "replace").decode("ascii")
        ascii_filename = ascii_filename.replace('"', "_").replace("\\", "_")
        encoded_filename = quote(download.original_filename, safe="")
        super().__init__(
            download.chunks,
            media_type=download.content_type,
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_filename}"; '
                    f"filename*=UTF-8''{encoded_filename}"
                ),
                "Content-Length": str(download.byte_size),
                "X-Content-Type-Options": "nosniff",
            },
        )
        self._manager = manager
        self._chunks = download.chunks

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._chunks.aclose()
            finally:
                await self._manager.__aexit__(None, None, None)


@router.post(
    "/vendors/{vendor_id}/documents",
    status_code=202,
    response_model=UploadResponse,
    openapi_extra=_INITIAL_UPLOAD_BODY,
)
async def upload_document(
    vendor_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_UPLOAD))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> UploadResponse:
    with _document_problems():
        await services.catalog.check_vendor_upload(principal, vendor_id)
        organization_id = principal.organization_id
        if organization_id is None:
            raise DocumentPermissionDenied
        key = _idempotency_key(idempotency_key)
        await enforce_upload_rate_limit(request, principal)
        async with parse_document_multipart(
            request,
            allowed_fields=frozenset({"document_type", "custom_type_label", "confirm_duplicate"}),
        ) as upload:
            try:
                fields = DocumentUploadFields.model_validate(upload.fields)
            except ValidationError as error:
                raise InvalidDocumentMultipart("Invalid document fields") from error
            result = await services.intake.upload_new_document(
                organization_id,
                vendor_id,
                principal.user_id,
                idempotency_key=key,
                document_type=fields.document_type,
                custom_type_label=fields.custom_type_label,
                source=upload.file,
                filename=upload.filename,
                declared_mime=upload.declared_mime,
                confirm_duplicate=_confirm_duplicate(upload.fields.get("confirm_duplicate")),
            )
            return UploadResponse.model_validate(result.response_body())


@router.post(
    "/documents/{document_id}/versions",
    status_code=202,
    response_model=UploadResponse,
    openapi_extra=_REPLACEMENT_BODY,
)
async def replace_document(
    document_id: UUID,
    request: Request,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_UPLOAD))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> UploadResponse:
    with _document_problems():
        await services.catalog.check_document_upload(principal, document_id)
        organization_id = principal.organization_id
        if organization_id is None:
            raise DocumentPermissionDenied
        key = _idempotency_key(idempotency_key)
        await enforce_upload_rate_limit(request, principal)
        async with parse_document_multipart(
            request, allowed_fields=frozenset({"confirm_duplicate"})
        ) as upload:
            result = await services.intake.replace_document(
                organization_id,
                document_id,
                principal.user_id,
                idempotency_key=key,
                source=upload.file,
                filename=upload.filename,
                declared_mime=upload.declared_mime,
                confirm_duplicate=_confirm_duplicate(upload.fields.get("confirm_duplicate")),
            )
            return UploadResponse.model_validate(result.response_body())


@router.get("/documents/{document_id}", response_model=DocumentResponse)
async def get_document(
    document_id: UUID,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_VIEW))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
) -> DocumentResponse:
    with _document_problems():
        return await services.catalog.get_document(principal, document_id)


@router.get("/documents/{document_id}/versions", response_model=DocumentVersionPageResponse)
async def list_document_versions(
    document_id: UUID,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_VIEW))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = None,
) -> DocumentVersionPageResponse:
    with _document_problems():
        return await services.catalog.list_versions(
            principal, document_id, limit=limit, cursor=cursor
        )


@router.get("/document-versions/{version_id}/download", response_class=StreamingResponse)
async def download_document_version(
    version_id: UUID,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_VIEW))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
) -> StreamingResponse:
    with _document_problems():
        manager = services.versions.download(principal, version_id)
        download = await manager.__aenter__()
        try:
            return _DownloadResponse(manager, download)
        except BaseException:
            await manager.__aexit__(None, None, None)
            raise


@router.post("/document-versions/{version_id}/archive", response_model=ArchivedDocumentVersion)
async def archive_document_version(
    version_id: UUID,
    principal: Annotated[Principal, Depends(document_action(Action.DOCUMENTS_ARCHIVE))],
    services: Annotated[DocumentServices, Depends(get_document_services)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ArchivedDocumentVersion:
    with _document_problems():
        return await services.versions.archive(
            principal, version_id, idempotency_key=idempotency_key or ""
        )
