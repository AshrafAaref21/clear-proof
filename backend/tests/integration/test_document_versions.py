import asyncio
import threading
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.policy import Principal
from app.db.session import tenant_session
from app.documents.validation import CHUNK_SIZE
from app.integrations.storage import LocalStorageBackend
from app.models.organizations import MembershipRole
from app.repositories.documents import DocumentRepository
from app.services.document_intake import DocumentIntakeService
from app.services.document_versions import (
    DocumentDownloadUnavailable,
    DocumentPermissionDenied,
    DocumentVersionNotFound,
    DocumentVersionService,
)
from app.services.idempotency import IdempotencyKeyConflict
from tests.integration.test_document_intake import make_pdf, upload
from tests.integration.test_document_repository import (
    document_tenants as document_tenants,
)
from tests.unit.test_document_validation import make_pdf_of_size


def principal(
    tenant: tuple[UUID, UUID, UUID],
    role: MembershipRole = MembershipRole.ADMIN,
    *,
    active: bool = True,
    can_archive: bool = False,
) -> Principal:
    return Principal(
        user_id=tenant[2],
        is_platform_staff=False,
        organization_id=tenant[0],
        membership_role=role,
        membership_active=active,
        can_archive=can_archive,
    )


async def test_archive_permissions_idempotency_and_cross_tenant_isolation(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    intake = DocumentIntakeService(async_session_factory, storage)
    service = DocumentVersionService(async_session_factory, storage)
    receipt = await upload(intake, tenant, make_pdf())
    for denied in (
        principal(tenant, MembershipRole.COMPLIANCE_OFFICER),
        principal(tenant, MembershipRole.READ_ONLY, can_archive=True),
        principal(tenant, active=False),
    ):
        with pytest.raises(DocumentPermissionDenied):
            await service.archive(denied, receipt.version_id, idempotency_key="denied")
    with pytest.raises(DocumentVersionNotFound):
        await service.archive(
            principal(document_tenants[1], MembershipRole.READ_ONLY),
            receipt.version_id,
            idempotency_key="cross-tenant",
        )
    with pytest.raises(DocumentVersionNotFound):
        await service.archive(principal(tenant), uuid4(), idempotency_key="missing")
    with pytest.raises(ValueError, match="Idempotency key is required"):
        await service.archive(principal(tenant), receipt.version_id, idempotency_key=" ")

    officer = principal(tenant, MembershipRole.COMPLIANCE_OFFICER, can_archive=True)
    first, replay = await asyncio.gather(
        service.archive(officer, receipt.version_id, idempotency_key="archive"),
        service.archive(officer, receipt.version_id, idempotency_key="archive"),
    )
    assert first == replay
    repeated = await service.archive(principal(tenant), receipt.version_id, idempotency_key="again")
    assert repeated == first
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'document_version.archived'")
            )
            == 1
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM idempotency_keys WHERE action = 'documents.archive'")
            )
            == 2
        )
    assert list(storage.list_temporary(tenant[0])) == []


async def test_archiving_latest_falls_back_and_preserves_version_metadata(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    organization_id, _, user_id = tenant
    storage = LocalStorageBackend(tmp_path)
    intake = DocumentIntakeService(async_session_factory, storage)
    service = DocumentVersionService(async_session_factory, storage)
    first = await upload(intake, tenant, make_pdf())
    second = await intake.replace_document(
        organization_id,
        first.document_id,
        user_id,
        idempotency_key="replacement",
        source=BytesIO(make_pdf(2)),
        filename="replacement.pdf",
        declared_mime="application/pdf",
    )
    async with tenant_session(async_session_factory, organization_id) as session:
        version = await DocumentRepository(session).get_version(organization_id, second.version_id)
        assert version is not None
        original = (
            version.object_key,
            version.sha256,
            version.byte_size,
            version.created_at,
        )
    archived = await service.archive(
        principal(tenant), second.version_id, idempotency_key="archive"
    )
    assert archived.archived_at is not None and archived.status == "uploaded"
    async with tenant_session(async_session_factory, organization_id) as session:
        repository = DocumentRepository(session)
        current = await repository.get_current_version(organization_id, first.document_id)
        version = await repository.get_version(organization_id, second.version_id)
        assert current is not None and current.id == first.version_id
        assert version is not None
        assert (
            version.object_key,
            version.sha256,
            version.byte_size,
            version.created_at,
        ) == original
    with pytest.raises(IdempotencyKeyConflict):
        await service.archive(principal(tenant), first.version_id, idempotency_key="archive")
    async with service.download(principal(tenant), second.version_id) as download:
        assert b"".join([chunk async for chunk in download.chunks]) == make_pdf(2)


@pytest.mark.parametrize("archived", [False, True])
async def test_all_active_roles_can_stream_and_audit_completed_downloads(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
    archived: bool,
) -> None:
    tenant = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    intake = DocumentIntakeService(async_session_factory, storage)
    service = DocumentVersionService(async_session_factory, storage)
    data = make_pdf()
    receipt = await upload(intake, tenant, data)
    if archived:
        await service.archive(principal(tenant), receipt.version_id, idempotency_key="archive")
    for role in (
        MembershipRole.ADMIN,
        MembershipRole.COMPLIANCE_OFFICER,
        MembershipRole.READ_ONLY,
    ):
        async with service.download(principal(tenant, role), receipt.version_id) as download:
            assert download.original_filename == "contract.pdf"
            assert download.content_type == "application/pdf"
            assert download.byte_size == len(data)
            assert b"".join([chunk async for chunk in download.chunks]) == data
    async with tenant_session(async_session_factory, tenant[0]) as session:
        rows = (
            await session.execute(
                text("""
            SELECT actor_type, actor_id, resource_type, resource_id, metadata FROM audit_events
            WHERE action = 'document_version.downloaded'
            """)
            )
        ).all()
        assert len(rows) == 3
        for row in rows:
            assert (
                row.actor_type,
                row.actor_id,
                row.resource_type,
                row.resource_id,
                row.metadata,
            ) == ("user", tenant[2], "document_version", receipt.version_id, {})


async def test_download_denials_pending_storage_and_incomplete_stream_are_not_audited(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    class PendingStorage(LocalStorageBackend):
        fail = True

        def promote(
            self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
        ) -> None:
            if self.fail:
                raise OSError("temporary storage failure")
            super().promote(organization_id, temporary_key, final_key, sha256)

    tenant = document_tenants[0]
    storage = PendingStorage(tmp_path)
    intake = DocumentIntakeService(async_session_factory, storage)
    service = DocumentVersionService(async_session_factory, storage)
    receipt = await upload(intake, tenant, make_pdf())
    assert not receipt.finalized
    with pytest.raises(DocumentVersionNotFound):
        async with service.download(principal(document_tenants[1]), receipt.version_id):
            pass
    with pytest.raises(DocumentPermissionDenied):
        async with service.download(principal(tenant, active=False), receipt.version_id):
            pass
    with pytest.raises(DocumentDownloadUnavailable):
        async with service.download(principal(tenant), receipt.version_id):
            pass
    storage.fail = False
    assert await intake.finalize(tenant[0], receipt.outbox_id)
    async with service.download(principal(tenant), receipt.version_id) as download:
        assert await anext(download.chunks)
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE action = 'document_version.downloaded'"
                )
            )
            == 0
        )


@pytest.mark.parametrize("failure", ["open", "read", "corrupt"])
async def test_storage_download_failures_do_not_create_audit_events(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
    failure: str,
) -> None:
    class FailedStream(BytesIO):
        def read(self, size: int = -1) -> bytes:
            raise OSError("failed read")

    class BrokenStorage(LocalStorageBackend):
        failure: str | None = None
        failed_stream: BytesIO | None = None

        def open(self, organization_id: UUID, key: str):
            if self.failure == "open":
                raise OSError("failed open")
            if self.failure in {"read", "corrupt"}:
                self.failed_stream = FailedStream() if self.failure == "read" else BytesIO(b"bad")
                return self.failed_stream
            return super().open(organization_id, key)

    tenant = document_tenants[0]
    storage = BrokenStorage(tmp_path)
    receipt = await upload(
        DocumentIntakeService(async_session_factory, storage), tenant, make_pdf()
    )
    storage.failure = failure
    service = DocumentVersionService(async_session_factory, storage)
    with pytest.raises(DocumentDownloadUnavailable):
        async with service.download(principal(tenant), receipt.version_id) as download:
            async for _ in download.chunks:
                pass
    if storage.failed_stream is not None:
        assert storage.failed_stream.closed
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE action = 'document_version.downloaded'"
                )
            )
            == 0
        )


async def test_archive_audit_failure_rolls_back_state_and_idempotency(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    receipt = await upload(
        DocumentIntakeService(async_session_factory, storage), tenant, make_pdf()
    )
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
            CREATE FUNCTION reject_archive_audit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected audit failure'; END; $$
            """)
        )
        await connection.execute(
            text("""
            CREATE TRIGGER reject_archive_audit BEFORE INSERT ON audit_events
            FOR EACH ROW EXECUTE FUNCTION reject_archive_audit()
            """)
        )
    service = DocumentVersionService(async_session_factory, storage)
    with pytest.raises(DBAPIError, match="injected audit failure"):
        await service.archive(principal(tenant), receipt.version_id, idempotency_key="archive")
    async with tenant_session(async_session_factory, tenant[0]) as session:
        version = await DocumentRepository(session).get_version(tenant[0], receipt.version_id)
        assert version is not None and version.archived_at is None
        assert (
            await session.scalar(
                text("SELECT count(*) FROM idempotency_keys WHERE action = 'documents.archive'")
            )
            == 0
        )


async def test_download_reads_bounded_chunks_and_closes_storage(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    class TrackingStorage(LocalStorageBackend):
        track = False
        read_sizes: list[int] = []
        opened_stream = None

        def open(self, organization_id: UUID, key: str):
            source = super().open(organization_id, key)
            if not self.track:
                return source

            class TrackedStream:
                def read(inner_self, size: int = -1) -> bytes:
                    assert 0 < size <= CHUNK_SIZE
                    self.read_sizes.append(size)
                    return source.read(size)

                def close(inner_self) -> None:
                    source.close()

            self.opened_stream = source
            return TrackedStream()

    tenant = document_tenants[0]
    storage = TrackingStorage(tmp_path)
    data = make_pdf_of_size(2 * 1024 * 1024 + 1)
    receipt = await upload(DocumentIntakeService(async_session_factory, storage), tenant, data)
    storage.track = True
    service = DocumentVersionService(async_session_factory, storage)
    async with service.download(principal(tenant), receipt.version_id) as download:
        chunks = [chunk async for chunk in download.chunks]
    assert len(chunks) > 1 and max(map(len, chunks)) <= CHUNK_SIZE
    assert b"".join(chunks) == data
    assert len(storage.read_sizes) > 1
    assert storage.opened_stream is not None and storage.opened_stream.closed


async def test_download_audit_failure_is_reported_after_streaming(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    data = make_pdf()
    receipt = await upload(DocumentIntakeService(async_session_factory, storage), tenant, data)
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
            CREATE FUNCTION reject_download_audit() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected audit failure'; END; $$
            """)
        )
        await connection.execute(
            text("""
            CREATE TRIGGER reject_download_audit BEFORE INSERT ON audit_events
            FOR EACH ROW EXECUTE FUNCTION reject_download_audit()
            """)
        )
    received: list[bytes] = []
    service = DocumentVersionService(async_session_factory, storage)
    with pytest.raises(DBAPIError, match="injected audit failure"):
        async with service.download(principal(tenant), receipt.version_id) as download:
            async for chunk in download.chunks:
                received.append(chunk)
    assert b"".join(received) == data
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE action = 'document_version.downloaded'"
                )
            )
            == 0
        )


async def test_cancelled_download_closes_stream_opened_in_worker_thread(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    opened = threading.Event()
    release = threading.Event()

    class BlockingStorage(LocalStorageBackend):
        block = False
        opened_stream = None

        def open(self, organization_id: UUID, key: str):
            stream = super().open(organization_id, key)
            if self.block:
                self.opened_stream = stream
                opened.set()
                if not release.wait(5):
                    stream.close()
                    raise TimeoutError("test stream was not released")
            return stream

    tenant = document_tenants[0]
    storage = BlockingStorage(tmp_path)
    receipt = await upload(
        DocumentIntakeService(async_session_factory, storage), tenant, make_pdf()
    )
    storage.block = True
    service = DocumentVersionService(async_session_factory, storage)

    async def perform() -> None:
        async with service.download(principal(tenant), receipt.version_id):
            pass

    task = asyncio.create_task(perform())
    try:
        assert await asyncio.to_thread(opened.wait, 5)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert storage.opened_stream is not None and storage.opened_stream.closed
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE action = 'document_version.downloaded'"
                )
            )
            == 0
        )
