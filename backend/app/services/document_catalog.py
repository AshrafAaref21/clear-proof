from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.policy import Action, Principal, can
from app.db.session import tenant_session
from app.repositories.documents import DocumentRepository
from app.repositories.vendors import VendorRepository
from app.schemas.documents import (
    DocumentResponse,
    DocumentVersionPageResponse,
    DocumentVersionResponse,
)
from app.services.document_versions import (
    DocumentPermissionDenied,
    DocumentVersionNotFound,
)


class DocumentVendorArchived(ValueError):
    pass


class DocumentCatalogService:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if principal.organization_id is None or not principal.membership_active:
            raise DocumentPermissionDenied
        return principal.organization_id

    async def check_vendor_upload(self, principal: Principal, vendor_id: UUID) -> None:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            vendor = await VendorRepository(session).get_by_id(organization_id, vendor_id)
            if vendor is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_UPLOAD):
                raise DocumentPermissionDenied
            if vendor.archived_at is not None:
                raise DocumentVendorArchived

    async def check_document_upload(self, principal: Principal, document_id: UUID) -> None:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            document = await DocumentRepository(session).get_by_id(organization_id, document_id)
            if document is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_UPLOAD):
                raise DocumentPermissionDenied
            vendor = await VendorRepository(session).get_by_id(organization_id, document.vendor_id)
            if vendor is None:
                raise DocumentVersionNotFound
            if vendor.archived_at is not None:
                raise DocumentVendorArchived

    async def get_document(self, principal: Principal, document_id: UUID) -> DocumentResponse:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            repository = DocumentRepository(session)
            document = await repository.get_by_id(organization_id, document_id)
            if document is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_VIEW):
                raise DocumentPermissionDenied
            current = await repository.get_current_version(organization_id, document_id)
            return DocumentResponse(
                id=document.id,
                vendor_id=document.vendor_id,
                document_type=document.document_type,
                custom_type_label=document.custom_type_label,
                created_at=document.created_at,
                current_version=(
                    DocumentVersionResponse.model_validate(current) if current else None
                ),
            )

    async def list_versions(
        self, principal: Principal, document_id: UUID, *, limit: int, cursor: str | None
    ) -> DocumentVersionPageResponse:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            repository = DocumentRepository(session)
            if await repository.get_by_id(organization_id, document_id) is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_VIEW):
                raise DocumentPermissionDenied
            versions, next_cursor = await repository.list_versions(
                organization_id, document_id, limit=limit, cursor=cursor
            )
            return DocumentVersionPageResponse(
                items=[DocumentVersionResponse.model_validate(version) for version in versions],
                next_cursor=next_cursor,
            )
