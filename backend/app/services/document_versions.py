import asyncio
import hashlib
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.policy import Action, Principal, can
from app.db.session import tenant_session
from app.documents.validation import CHUNK_SIZE
from app.integrations.storage import StorageBackend
from app.models.audit import AuditEvent
from app.repositories.document_outbox import DocumentOutboxRepository
from app.repositories.documents import DocumentRepository
from app.services.document_intake import _run_blocking
from app.services.idempotency import IdempotencyService, validate_idempotency_key_length


class DocumentVersionNotFound(ValueError):
    pass


class DocumentPermissionDenied(ValueError):
    pass


class DocumentDownloadUnavailable(ValueError):
    pass


class DocumentIdempotencyKeyRequired(ValueError):
    pass


class ArchivedDocumentVersion(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    id: UUID
    document_id: UUID
    version_number: int
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    page_count: int | None
    uploaded_by_user_id: UUID
    created_at: datetime
    status: str
    archived_at: datetime


@dataclass(frozen=True, slots=True)
class DocumentDownload:
    original_filename: str
    content_type: str
    byte_size: int
    chunks: AsyncGenerator[bytes, None]


class DocumentVersionService:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], storage: StorageBackend
    ) -> None:
        self._session_factory = session_factory
        self._storage = storage

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if principal.organization_id is None:
            raise DocumentPermissionDenied
        return principal.organization_id

    async def archive(
        self, principal: Principal, version_id: UUID, *, idempotency_key: str
    ) -> ArchivedDocumentVersion:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            version = await DocumentRepository(session).get_version(
                organization_id, version_id, for_update=True
            )
            if version is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_ARCHIVE):
                raise DocumentPermissionDenied
            if not idempotency_key.strip():
                raise DocumentIdempotencyKeyRequired("Idempotency key is required")
            validate_idempotency_key_length(idempotency_key)
            idempotency = IdempotencyService(session)
            payload: dict[str, object] = {"document_version_id": str(version_id)}
            replay = await idempotency.get_replay(
                organization_id=organization_id,
                action="documents.archive",
                idempotency_key=idempotency_key,
                payload=payload,
            )
            if replay is not None:
                return ArchivedDocumentVersion.model_validate(replay.response_body)
            if version.archived_at is None:
                version.archived_at = datetime.now(UTC)
                session.add(
                    AuditEvent(
                        organization_id=organization_id,
                        actor_type="user",
                        actor_id=principal.user_id,
                        action="document_version.archived",
                        resource_type="document_version",
                        resource_id=version_id,
                    )
                )
                await session.flush()
            result = ArchivedDocumentVersion.model_validate(version)
            idempotency.store_response(
                organization_id=organization_id,
                action="documents.archive",
                idempotency_key=idempotency_key,
                payload=payload,
                status_code=200,
                response_body=result.model_dump(mode="json"),
            )
            return result

    @asynccontextmanager
    async def download(
        self, principal: Principal, version_id: UUID
    ) -> AsyncIterator[DocumentDownload]:
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            version = await DocumentRepository(session).get_version(organization_id, version_id)
            if version is None:
                raise DocumentVersionNotFound
            if not can(principal, Action.DOCUMENTS_VIEW):
                raise DocumentPermissionDenied
            outbox = await DocumentOutboxRepository(session).get_by_version(
                organization_id, version_id
            )
            if outbox is None or outbox.finalized_at is None:
                raise DocumentDownloadUnavailable
            object_key = version.object_key
            filename = version.original_filename
            content_type = version.content_type
            byte_size = version.byte_size
            sha256 = version.sha256

        opened_stream: BinaryIO | None = None

        def open_stream() -> BinaryIO:
            nonlocal opened_stream
            opened_stream = self._storage.open(organization_id, object_key)
            return opened_stream

        try:
            stream = await _run_blocking(open_stream)
        except asyncio.CancelledError:
            if opened_stream is not None:
                with suppress(Exception):
                    await _run_blocking(opened_stream.close)
            raise
        except Exception as error:
            raise DocumentDownloadUnavailable from error
        try:
            yield DocumentDownload(
                original_filename=filename,
                content_type=content_type,
                byte_size=byte_size,
                chunks=self._stream_and_audit(
                    stream, principal, version_id, byte_size=byte_size, sha256=sha256
                ),
            )
        finally:
            await _run_blocking(stream.close)

    async def _stream_and_audit(
        self,
        stream: BinaryIO,
        principal: Principal,
        version_id: UUID,
        *,
        byte_size: int,
        sha256: str,
    ) -> AsyncGenerator[bytes, None]:
        digest = hashlib.sha256()
        total = 0
        while True:
            try:
                chunk = await _run_blocking(lambda: stream.read(CHUNK_SIZE))
            except Exception as error:
                raise DocumentDownloadUnavailable from error
            if not chunk:
                break
            total += len(chunk)
            if total > byte_size:
                raise DocumentDownloadUnavailable
            digest.update(chunk)
            yield chunk
        if total != byte_size or digest.hexdigest() != sha256:
            raise DocumentDownloadUnavailable
        organization_id = self._organization_id(principal)
        async with tenant_session(self._session_factory, organization_id) as session:
            session.add(
                AuditEvent(
                    organization_id=organization_id,
                    actor_type="user",
                    actor_id=principal.user_id,
                    action="document_version.downloaded",
                    resource_type="document_version",
                    resource_id=version_id,
                )
            )
            await session.flush()
