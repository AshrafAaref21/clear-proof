import asyncio
import hashlib
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Literal, cast
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import tenant_session
from app.documents.validation import (
    CHUNK_SIZE,
    MAX_UPLOAD_BYTES,
    DocumentLimitExceeded,
    validate_upload,
)
from app.integrations.storage import (
    StorageBackend,
    StorageIntegrityError,
    new_object_key,
)
from app.models.audit import AuditEvent
from app.models.requirements import RequirementDocumentType
from app.repositories.document_outbox import DocumentOutboxRepository
from app.repositories.documents import DocumentRepository
from app.repositories.vendors import VendorRepository
from app.services.idempotency import IdempotencyService, validate_idempotency_key_length

logger = structlog.get_logger(__name__)


class IntakeVendorUnavailable(ValueError):
    pass


class IntakeDocumentConflict(ValueError):
    def __init__(self, document_id: UUID) -> None:
        super().__init__("Document slot already exists")
        self.document_id = document_id


class IntakeDocumentUnavailable(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DuplicateVersionReference:
    document_id: UUID
    version_id: UUID


class DuplicateDocumentConflict(ValueError):
    confirm_duplicate = True

    def __init__(self, duplicates: list[DuplicateVersionReference]) -> None:
        super().__init__("Duplicate document requires confirmation")
        self.duplicates = duplicates


class _StoredSuccess(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID
    status: Literal["uploaded"] = "uploaded"


class _StoredSlotConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["slot_conflict"] = "slot_conflict"
    document_id: UUID


class _StoredDuplicateReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: UUID
    version_id: UUID


class _StoredDuplicateConflict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["duplicate_document"] = "duplicate_document"
    duplicates: list[_StoredDuplicateReference]
    confirm_duplicate: Literal[True] = True


@dataclass(frozen=True, slots=True)
class UploadReceipt:
    document_id: UUID
    version_id: UUID
    outbox_id: UUID
    finalized: bool

    def response_body(self) -> dict[str, object]:
        return _StoredSuccess(document_id=self.document_id, version_id=self.version_id).model_dump(
            mode="json"
        )


@dataclass(frozen=True, slots=True)
class _UploadMetadata:
    filename: str
    content_type: str
    byte_size: int
    sha256: str
    page_count: int | None


@dataclass(frozen=True, slots=True)
class _StagedMetadata:
    byte_size: int
    sha256: str


@dataclass(slots=True)
class _StageState:
    owned: bool = False


class _HashingSource:
    def __init__(self, source: BinaryIO) -> None:
        self._source = source
        self.digest = hashlib.sha256()
        self.byte_size = 0

    def read(self, size: int = CHUNK_SIZE) -> bytes:
        chunk = self._source.read(min(size, CHUNK_SIZE))
        self.byte_size += len(chunk)
        if self.byte_size > MAX_UPLOAD_BYTES:
            raise DocumentLimitExceeded("File exceeds the size limit")
        self.digest.update(chunk)
        return chunk


async def _run_blocking[Result](operation: Callable[[], Result]) -> Result:
    task = asyncio.create_task(asyncio.to_thread(operation))
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            cancellation = error
        except Exception:
            break
    if cancellation is not None:
        with suppress(Exception):
            task.result()
        raise cancellation
    return task.result()


class DocumentIntakeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: StorageBackend,
        *,
        max_concurrent_uploads: int = 4,
    ) -> None:
        if max_concurrent_uploads < 1:
            raise ValueError("max_concurrent_uploads must be positive")
        self._session_factory = session_factory
        self._storage = storage
        self._upload_slots = asyncio.Semaphore(max_concurrent_uploads)

    def _stage(
        self,
        organization_id: UUID,
        temporary_key: str,
        source: BinaryIO,
        state: _StageState,
    ) -> _StagedMetadata:
        hashing_source = _HashingSource(source)
        self._storage.put(organization_id, temporary_key, cast(BinaryIO, hashing_source))
        state.owned = True
        return _StagedMetadata(hashing_source.byte_size, hashing_source.digest.hexdigest())

    def _validate_staged(
        self,
        organization_id: UUID,
        temporary_key: str,
        filename: str,
        declared_mime: str | None,
        metadata: _StagedMetadata,
    ) -> _UploadMetadata:
        with (
            self._storage.open(organization_id, temporary_key) as staged,
            validate_upload(staged, filename=filename, declared_mime=declared_mime) as upload,
        ):
            if upload.byte_size != metadata.byte_size or upload.sha256 != metadata.sha256:
                raise StorageIntegrityError("Staged object checksum does not match")
            return _UploadMetadata(
                filename=upload.original_filename,
                content_type=upload.content_type,
                byte_size=upload.byte_size,
                sha256=upload.sha256,
                page_count=upload.page_count,
            )

    async def upload_new_document(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        user_id: UUID,
        *,
        idempotency_key: str,
        document_type: RequirementDocumentType,
        custom_type_label: str | None,
        source: BinaryIO,
        filename: str,
        declared_mime: str | None,
        confirm_duplicate: bool = False,
    ) -> UploadReceipt:
        async with self._upload_slots:
            return await self._upload_document(
                organization_id,
                user_id,
                vendor_id=vendor_id,
                document_id=None,
                idempotency_key=idempotency_key,
                document_type=document_type,
                custom_type_label=custom_type_label,
                source=source,
                filename=filename,
                declared_mime=declared_mime,
                confirm_duplicate=confirm_duplicate,
            )

    async def replace_document(
        self,
        organization_id: UUID,
        document_id: UUID,
        user_id: UUID,
        *,
        idempotency_key: str,
        source: BinaryIO,
        filename: str,
        declared_mime: str | None,
        confirm_duplicate: bool = False,
    ) -> UploadReceipt:
        async with self._upload_slots:
            return await self._upload_document(
                organization_id,
                user_id,
                vendor_id=None,
                document_id=document_id,
                idempotency_key=idempotency_key,
                document_type=None,
                custom_type_label=None,
                source=source,
                filename=filename,
                declared_mime=declared_mime,
                confirm_duplicate=confirm_duplicate,
            )

    async def _upload_document(
        self,
        organization_id: UUID,
        user_id: UUID,
        *,
        vendor_id: UUID | None,
        document_id: UUID | None,
        idempotency_key: str,
        document_type: RequirementDocumentType | None,
        custom_type_label: str | None,
        source: BinaryIO,
        filename: str,
        declared_mime: str | None,
        confirm_duplicate: bool,
    ) -> UploadReceipt:
        if not idempotency_key.strip():
            raise ValueError("Idempotency key is required")
        validate_idempotency_key_length(idempotency_key)
        temporary_key = new_object_key(organization_id, temporary=True)
        final_key = new_object_key(organization_id, temporary=False)
        state = _StageState()
        rejection: IntakeDocumentConflict | DuplicateDocumentConflict | None = None
        receipt: UploadReceipt | None = None
        try:
            async with tenant_session(self._session_factory, organization_id) as session:
                outbox_repository = DocumentOutboxRepository(session)
                await outbox_repository.lock_temporary_key(
                    organization_id, temporary_key, wait=True
                )
                try:
                    documents = DocumentRepository(session)
                    document = None
                    if document_id is not None:
                        document = await documents.get_by_id(organization_id, document_id)
                        if document is None:
                            raise IntakeDocumentUnavailable
                        vendor_id = document.vendor_id
                    if vendor_id is None:
                        raise ValueError("Vendor is required")
                    staged = await _run_blocking(
                        lambda: self._stage(organization_id, temporary_key, source, state)
                    )
                    action = "documents.replace" if document_id is not None else "documents.upload"
                    payload: dict[str, object] = {
                        "vendor_id": str(vendor_id),
                        "document_id": str(document_id) if document_id else None,
                        "document_type": document_type.value if document_type else None,
                        "custom_type_label": custom_type_label,
                        "filename": filename,
                        "declared_mime": declared_mime,
                        "confirm_duplicate": confirm_duplicate,
                        "sha256": staged.sha256,
                        "byte_size": staged.byte_size,
                    }
                    idempotency = IdempotencyService(session)
                    replay = await idempotency.get_replay(
                        organization_id=organization_id,
                        action=action,
                        idempotency_key=idempotency_key,
                        payload=payload,
                    )
                    if replay is not None:
                        if replay.status_code == 202:
                            stored = _StoredSuccess.model_validate(replay.response_body)
                            outbox = await outbox_repository.get_by_version(
                                organization_id, stored.version_id
                            )
                            if outbox is None:
                                raise RuntimeError("Stored upload response has no outbox record")
                            receipt = UploadReceipt(
                                document_id=stored.document_id,
                                version_id=stored.version_id,
                                outbox_id=outbox.id,
                                finalized=outbox.finalized_at is not None,
                            )
                        elif replay.status_code == 409:
                            if replay.response_body.get("kind") == "slot_conflict":
                                conflict = _StoredSlotConflict.model_validate(replay.response_body)
                                rejection = IntakeDocumentConflict(conflict.document_id)
                            else:
                                conflict_duplicates = _StoredDuplicateConflict.model_validate(
                                    replay.response_body
                                )
                                rejection = DuplicateDocumentConflict(
                                    [
                                        DuplicateVersionReference(item.document_id, item.version_id)
                                        for item in conflict_duplicates.duplicates
                                    ]
                                )
                        else:
                            raise RuntimeError("Unexpected stored upload response")
                    else:
                        vendor = await VendorRepository(session).get_by_id_for_update(
                            organization_id, vendor_id
                        )
                        if vendor is None or vendor.archived_at is not None:
                            raise IntakeVendorUnavailable
                        metadata = await _run_blocking(
                            lambda: self._validate_staged(
                                organization_id,
                                temporary_key,
                                filename,
                                declared_mime,
                                staged,
                            )
                        )
                        existing = None
                        if document_id is None:
                            if document_type is None:
                                raise ValueError("Document type is required")
                            existing = await documents.get_by_slot(
                                organization_id,
                                vendor_id,
                                document_type,
                                custom_type_label,
                            )
                        duplicates = await documents.find_duplicates(
                            organization_id, vendor_id, metadata.sha256
                        )
                        conflict_body: _StoredSlotConflict | _StoredDuplicateConflict
                        if existing is not None:
                            rejection = IntakeDocumentConflict(existing.id)
                            conflict_body = _StoredSlotConflict(document_id=existing.id)
                        elif duplicates and not confirm_duplicate:
                            references = [
                                DuplicateVersionReference(item.document_id, item.id)
                                for item in duplicates
                            ]
                            rejection = DuplicateDocumentConflict(references)
                            conflict_body = _StoredDuplicateConflict(
                                duplicates=[
                                    _StoredDuplicateReference(
                                        document_id=item.document_id,
                                        version_id=item.version_id,
                                    )
                                    for item in references
                                ]
                            )
                        if rejection is not None:
                            idempotency.store_response(
                                organization_id=organization_id,
                                action=action,
                                idempotency_key=idempotency_key,
                                payload=payload,
                                status_code=409,
                                response_body=conflict_body.model_dump(mode="json"),
                            )
                        else:
                            if document is None:
                                if document_type is None:
                                    raise ValueError("Document type is required")
                                document = await documents.create(
                                    organization_id,
                                    vendor_id=vendor_id,
                                    document_type=document_type,
                                    custom_type_label=custom_type_label,
                                )
                                if document is None:
                                    raise RuntimeError(
                                        "Document slot changed while vendor was locked"
                                    )
                            version = await documents.append_version(
                                organization_id,
                                document.id,
                                object_key=final_key,
                                original_filename=metadata.filename,
                                content_type=metadata.content_type,
                                byte_size=metadata.byte_size,
                                sha256=metadata.sha256,
                                page_count=metadata.page_count,
                                uploaded_by_user_id=user_id,
                            )
                            if version is None:
                                raise RuntimeError("Document could not be loaded")
                            outbox = outbox_repository.create(
                                organization_id, version.id, temporary_key
                            )
                            audit_metadata: dict[str, object] = {}
                            if duplicates:
                                audit_metadata["duplicate_versions"] = [
                                    {
                                        "document_id": str(item.document_id),
                                        "version_id": str(item.id),
                                    }
                                    for item in duplicates
                                ]
                            session.add(
                                AuditEvent(
                                    organization_id=organization_id,
                                    actor_type="user",
                                    actor_id=user_id,
                                    action="document_version.uploaded",
                                    resource_type="document_version",
                                    resource_id=version.id,
                                    event_metadata=audit_metadata,
                                )
                            )
                            idempotency.store_response(
                                organization_id=organization_id,
                                action=action,
                                idempotency_key=idempotency_key,
                                payload=payload,
                                status_code=202,
                                response_body=_StoredSuccess(
                                    document_id=document.id, version_id=version.id
                                ).model_dump(mode="json"),
                            )
                            receipt = UploadReceipt(
                                document_id=document.id,
                                version_id=version.id,
                                outbox_id=outbox.id,
                                finalized=False,
                            )
                    if replay is not None or rejection is not None:
                        try:
                            await _run_blocking(
                                lambda: self._storage.delete(organization_id, temporary_key)
                            )
                            state.owned = False
                        except Exception as error:
                            logger.warning(
                                "document_staging_cleanup_failed",
                                organization_id=str(organization_id),
                                error_type=type(error).__name__,
                            )
                    await session.flush()
                except BaseException:
                    if state.owned:
                        try:
                            await _run_blocking(
                                lambda: self._storage.delete(organization_id, temporary_key)
                            )
                        except Exception as error:
                            logger.warning(
                                "document_staging_cleanup_failed",
                                organization_id=str(organization_id),
                                error_type=type(error).__name__,
                            )
                    raise
        except BaseException:
            if state.owned:
                try:
                    await self._delete_unreferenced(organization_id, temporary_key)
                except Exception as error:
                    logger.warning(
                        "document_orphan_cleanup_failed",
                        organization_id=str(organization_id),
                        error_type=type(error).__name__,
                    )
            raise

        if rejection is not None:
            raise rejection
        if receipt is None:
            raise RuntimeError("Upload produced no response")
        if replay is not None:
            return receipt

        finalized = False
        try:
            finalized = await self.finalize(organization_id, receipt.outbox_id)
        except Exception as error:
            logger.warning(
                "document_finalization_pending",
                organization_id=str(organization_id),
                document_version_id=str(receipt.version_id),
                outbox_id=str(receipt.outbox_id),
                error_type=type(error).__name__,
            )
        return UploadReceipt(
            document_id=receipt.document_id,
            version_id=receipt.version_id,
            outbox_id=receipt.outbox_id,
            finalized=finalized,
        )

    async def finalize(self, organization_id: UUID, outbox_id: UUID) -> bool:
        async with tenant_session(self._session_factory, organization_id) as session:
            repository = DocumentOutboxRepository(session)
            record = await repository.get_for_update(organization_id, outbox_id)
            if record is None:
                return False
            outbox, version = record
            if outbox.finalized_at is not None:
                return True
            await repository.lock_temporary_key(organization_id, outbox.temporary_key, wait=True)
            await _run_blocking(
                lambda: self._storage.promote(
                    organization_id,
                    outbox.temporary_key,
                    version.object_key,
                    version.sha256,
                )
            )
            outbox.finalized_at = datetime.now(UTC)
            await session.flush()
            return True

    async def _delete_unreferenced(self, organization_id: UUID, temporary_key: str) -> bool:
        async with tenant_session(self._session_factory, organization_id) as session:
            repository = DocumentOutboxRepository(session)
            if not await repository.lock_temporary_key(organization_id, temporary_key, wait=False):
                return False
            if await repository.key_is_referenced(organization_id, temporary_key):
                return False
            await _run_blocking(lambda: self._storage.delete(organization_id, temporary_key))
            return True

    async def reconcile_pending(self, organization_id: UUID, *, limit: int = 100) -> int:
        if limit < 1:
            raise ValueError("Reconciliation limit must be positive")
        async with tenant_session(self._session_factory, organization_id) as session:
            pending_ids = await DocumentOutboxRepository(session).list_pending_finalization(
                organization_id, limit=limit
            )
        finalized = 0
        for outbox_id in pending_ids:
            try:
                if await self.finalize(organization_id, outbox_id):
                    finalized += 1
            except Exception as error:
                logger.warning(
                    "document_finalization_pending",
                    organization_id=str(organization_id),
                    outbox_id=str(outbox_id),
                    error_type=type(error).__name__,
                )
        return finalized

    async def cleanup_orphans(self, organization_id: UUID, *, older_than: datetime) -> int:
        if older_than.tzinfo is None or older_than.utcoffset() is None:
            raise ValueError("Orphan cutoff must be timezone-aware")
        objects = await _run_blocking(lambda: list(self._storage.list_temporary(organization_id)))
        deleted = 0
        for key, modified_at in objects:
            if modified_at < older_than.timestamp() and await self._delete_unreferenced(
                organization_id, key
            ):
                deleted += 1
        return deleted
