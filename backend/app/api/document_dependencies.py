from dataclasses import dataclass
from typing import cast

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.errors import ApiProblem
from app.core.policy import Principal
from app.core.rate_limit import RateLimitUnavailable, check_rate_limit
from app.integrations.storage import get_storage_backend
from app.services.document_catalog import DocumentCatalogService
from app.services.document_intake import DocumentIntakeService
from app.services.document_versions import DocumentVersionService


@dataclass(frozen=True, slots=True)
class DocumentServices:
    catalog: DocumentCatalogService
    intake: DocumentIntakeService
    versions: DocumentVersionService


async def get_document_services(request: Request) -> DocumentServices:
    if not hasattr(request.app.state, "document_services"):
        session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
        storage = getattr(request.app.state, "storage_backend", None)
        if storage is None:
            storage = get_storage_backend()
        request.app.state.document_services = DocumentServices(
            catalog=DocumentCatalogService(session_factory),
            intake=DocumentIntakeService(session_factory, storage),
            versions=DocumentVersionService(session_factory, storage),
        )
    return cast(DocumentServices, request.app.state.document_services)


async def enforce_upload_rate_limit(request: Request, principal: Principal) -> None:
    if principal.organization_id is None:
        raise ApiProblem(status=403, type="urn:clearproof:problem:forbidden", title="Forbidden")
    settings = get_settings()
    try:
        result = await check_rate_limit(
            request.app.state.redis,
            f"documents:upload:{principal.organization_id}:{principal.user_id}",
            limit=settings.document_upload_limit,
            window_seconds=settings.document_upload_window_seconds,
        )
    except RateLimitUnavailable as error:
        raise ApiProblem(
            status=503,
            type="urn:clearproof:problem:upload-unavailable",
            title="Uploads temporarily unavailable",
        ) from error
    if not result.allowed:
        raise ApiProblem(
            status=429,
            type="urn:clearproof:problem:rate-limited",
            title="Too many requests",
            headers={"Retry-After": str(max(result.retry_after_seconds, 1))},
        )
