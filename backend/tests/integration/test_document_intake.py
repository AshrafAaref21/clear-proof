import asyncio
import threading
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from pypdf import PdfWriter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.db.session import tenant_session
from app.documents.validation import MalformedDocument
from app.integrations.storage import LocalStorageBackend, new_object_key
from app.models.requirements import RequirementDocumentType
from app.repositories.document_outbox import DocumentOutboxRepository
from app.repositories.documents import DocumentRepository
from app.services.document_intake import (
    DocumentIntakeService,
    DuplicateDocumentConflict,
    IntakeDocumentConflict,
    IntakeDocumentUnavailable,
    IntakeVendorUnavailable,
)
from app.services.idempotency import IdempotencyKeyConflict
from tests.integration.test_document_repository import (
    document_tenants as document_tenants,
)


def make_pdf(pages: int = 1) -> bytes:
    output = BytesIO()
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    writer.write(output)
    return output.getvalue()


async def upload(
    service: DocumentIntakeService,
    tenant: tuple[UUID, UUID, UUID],
    data: bytes,
    *,
    idempotency_key: str | None = None,
    document_type: RequirementDocumentType = RequirementDocumentType.CONTRACT,
    confirm_duplicate: bool = False,
):
    organization_id, vendor_id, user_id = tenant
    return await service.upload_new_document(
        organization_id,
        vendor_id,
        user_id,
        idempotency_key=idempotency_key or uuid4().hex,
        document_type=document_type,
        custom_type_label=None,
        source=BytesIO(data),
        filename="contract.pdf",
        declared_mime="application/pdf",
        confirm_duplicate=confirm_duplicate,
    )


async def test_duplicate_across_types_and_archived_versions_requires_confirmation(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    organization_id = tenant[0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    data = make_pdf()
    first = await upload(service, tenant, data, idempotency_key="first")
    async with tenant_session(async_session_factory, organization_id) as session:
        await session.execute(
            text("UPDATE document_versions SET archived_at = now() WHERE id = :id"),
            {"id": first.version_id},
        )

    for _ in range(2):
        with pytest.raises(DuplicateDocumentConflict) as error:
            await upload(
                service,
                tenant,
                data,
                idempotency_key="duplicate",
                document_type=RequirementDocumentType.TAX_FORM,
            )
        assert [(item.document_id, item.version_id) for item in error.value.duplicates] == [
            (first.document_id, first.version_id)
        ]
        assert error.value.confirm_duplicate
    with pytest.raises(IdempotencyKeyConflict):
        await upload(
            service,
            tenant,
            data,
            idempotency_key="duplicate",
            document_type=RequirementDocumentType.TAX_FORM,
            confirm_duplicate=True,
        )
    async with tenant_session(async_session_factory, organization_id) as session:
        for table_name in ("documents", "document_versions", "document_outbox"):
            count_queries = {
                "documents": text("SELECT count(*) FROM documents"),
                "document_versions": text("SELECT count(*) FROM document_versions"),
                "document_outbox": text("SELECT count(*) FROM document_outbox"),
            }
            assert await session.scalar(count_queries[table_name]) == 1
        assert await session.scalar(text("SELECT count(*) FROM audit_events")) == 1
    assert list(storage.list_temporary(organization_id)) == []

    confirmed = await upload(
        service,
        tenant,
        data,
        idempotency_key="confirmed",
        document_type=RequirementDocumentType.TAX_FORM,
        confirm_duplicate=True,
    )
    assert confirmed.document_id != first.document_id
    async with tenant_session(async_session_factory, organization_id) as session:
        metadata = await session.scalar(
            text("SELECT metadata FROM audit_events WHERE resource_id = :version_id"),
            {"version_id": confirmed.version_id},
        )
        assert metadata == {
            "duplicate_versions": [
                {
                    "document_id": str(first.document_id),
                    "version_id": str(first.version_id),
                }
            ]
        }
    other = await upload(service, document_tenants[1], data, idempotency_key="other-org")
    assert other.version_id != first.version_id


async def test_replacement_is_append_only_and_idempotent(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    organization_id, _, user_id = tenant = document_tenants[0]
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    first = await upload(service, tenant, make_pdf(), idempotency_key="initial")

    async def replace(data: bytes, key: str, *, confirm: bool = False):
        return await service.replace_document(
            organization_id,
            first.document_id,
            user_id,
            idempotency_key=key,
            source=BytesIO(data),
            filename="replacement.pdf",
            declared_mime="application/pdf",
            confirm_duplicate=confirm,
        )

    second = await replace(make_pdf(2), "replace")
    replay = await replace(make_pdf(2), "replace")
    assert (replay.document_id, replay.version_id) == (
        second.document_id,
        second.version_id,
    )
    assert replay.response_body() == second.response_body()
    with pytest.raises(IdempotencyKeyConflict):
        await replace(make_pdf(3), "replace")
    with pytest.raises(DuplicateDocumentConflict) as error:
        await replace(make_pdf(), "duplicate-replacement")
    assert error.value.duplicates[0].version_id == first.version_id
    third = await replace(make_pdf(), "confirmed-replacement", confirm=True)
    async with tenant_session(async_session_factory, organization_id) as session:
        result = await session.execute(
            text("""
            SELECT id, version_number, page_count, sha256, object_key
            FROM document_versions WHERE document_id = :id ORDER BY version_number
            """),
            {"id": first.document_id},
        )
        versions = result.all()
        assert [row.version_number for row in versions] == [1, 2, 3]
        assert [row.id for row in versions] == [
            first.version_id,
            second.version_id,
            third.version_id,
        ]
        assert [row.page_count for row in versions] == [1, 2, 1]
        assert versions[0].sha256 == versions[2].sha256
        assert len({row.object_key for row in versions}) == 3
        assert await session.scalar(text("SELECT count(*) FROM document_outbox")) == 3
        assert await session.scalar(text("SELECT count(*) FROM audit_events")) == 3
        assert (
            await session.scalar(
                text("SELECT count(*) FROM idempotency_keys WHERE status_code = 202")
            )
            == 3
        )


async def test_existing_slot_conflict_is_replayed_with_document_reference(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    tenant = document_tenants[0]
    first = await upload(service, tenant, make_pdf(), idempotency_key="first")
    for _ in range(2):
        with pytest.raises(IntakeDocumentConflict) as error:
            await upload(service, tenant, make_pdf(2), idempotency_key="existing-slot")
        assert error.value.document_id == first.document_id
    with pytest.raises(IdempotencyKeyConflict):
        await upload(service, tenant, make_pdf(3), idempotency_key="existing-slot")


async def test_concurrent_idempotency_and_duplicate_checks_are_serialized(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    organization_id = document_tenants[0][0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    tenant = document_tenants[0]
    data = make_pdf()
    first, replay = await asyncio.gather(
        upload(service, tenant, data, idempotency_key="same-key"),
        upload(service, tenant, data, idempotency_key="same-key"),
    )
    assert (first.document_id, first.version_id) == (
        replay.document_id,
        replay.version_id,
    )
    async with tenant_session(async_session_factory, organization_id) as session:
        for query in (
            "SELECT count(*) FROM documents",
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events",
            "SELECT count(*) FROM idempotency_keys",
        ):
            assert await session.scalar(text(query)) == 1
    assert list(storage.list_temporary(organization_id)) == []

    results = await asyncio.gather(
        upload(
            service,
            tenant,
            make_pdf(2),
            idempotency_key="tax",
            document_type=RequirementDocumentType.TAX_FORM,
        ),
        upload(
            service,
            tenant,
            make_pdf(2),
            idempotency_key="license",
            document_type=RequirementDocumentType.BUSINESS_LICENSE,
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(item, DuplicateDocumentConflict) for item in results) == 1
    assert sum(not isinstance(item, BaseException) for item in results) == 1


async def test_concurrent_changed_requests_conflict_and_do_not_create_two_versions(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    results = await asyncio.gather(
        upload(service, tenant, make_pdf(), idempotency_key="same-key"),
        upload(service, tenant, make_pdf(2), idempotency_key="same-key"),
        return_exceptions=True,
    )
    assert sum(isinstance(item, IdempotencyKeyConflict) for item in results) == 1
    assert sum(not isinstance(item, BaseException) for item in results) == 1
    async with tenant_session(async_session_factory, tenant[0]) as session:
        assert await session.scalar(text("SELECT count(*) FROM document_versions")) == 1
        row = (
            await session.execute(
                text("""
            SELECT status_code, response_body FROM idempotency_keys WHERE key = 'same-key'
            """)
            )
        ).one()
        assert row.status_code == 202
        assert set(row.response_body) == {"document_id", "version_id", "status"}
        assert row.response_body["status"] == "uploaded"


async def test_idempotency_key_is_required(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    organization_id, vendor_id, user_id = document_tenants[0]
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    with pytest.raises(ValueError, match="Idempotency key is required"):
        await service.upload_new_document(
            organization_id,
            vendor_id,
            user_id,
            idempotency_key="  ",
            document_type=RequirementDocumentType.CONTRACT,
            custom_type_label=None,
            source=BytesIO(make_pdf()),
            filename="file.pdf",
            declared_mime="application/pdf",
        )
    async with tenant_session(async_session_factory, organization_id) as session:
        assert await session.scalar(text("SELECT count(*) FROM document_versions")) == 0
        assert await session.scalar(text("SELECT count(*) FROM idempotency_keys")) == 0


async def test_concurrent_replacements_append_distinct_versions(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    organization_id, _, user_id = tenant = document_tenants[0]
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    first = await upload(service, tenant, make_pdf())

    async def replace(pages: int):
        return await service.replace_document(
            organization_id,
            first.document_id,
            user_id,
            idempotency_key=f"replace-{pages}",
            source=BytesIO(make_pdf(pages)),
            filename="replacement.pdf",
            declared_mime="application/pdf",
        )

    replacements = await asyncio.gather(replace(2), replace(3))
    async with tenant_session(async_session_factory, organization_id) as session:
        rows = (
            await session.execute(
                text("""
            SELECT id, version_number FROM document_versions
            WHERE document_id = :id ORDER BY version_number
            """),
                {"id": first.document_id},
            )
        ).all()
        assert [row.version_number for row in rows] == [1, 2, 3]
        assert {row.id for row in rows[1:]} == {item.version_id for item in replacements}


async def test_replay_response_is_stable_after_later_finalization(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    class FailingOnceStorage(LocalStorageBackend):
        fail = True

        def promote(
            self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
        ) -> None:
            if self.fail:
                self.fail = False
                raise OSError("temporary storage failure")
            super().promote(organization_id, temporary_key, final_key, sha256)

    tenant = document_tenants[0]
    service = DocumentIntakeService(async_session_factory, FailingOnceStorage(tmp_path))
    first = await upload(service, tenant, make_pdf(), idempotency_key="pending")
    assert not first.finalized
    assert await service.finalize(tenant[0], first.outbox_id)
    replay = await upload(service, tenant, make_pdf(), idempotency_key="pending")
    assert replay.finalized
    assert replay.response_body() == first.response_body()
    async with tenant_session(async_session_factory, tenant[0]) as session:
        stored = await session.scalar(
            text("SELECT response_body FROM idempotency_keys WHERE key = 'pending'")
        )
        assert stored == replay.response_body()


async def test_successful_replay_survives_later_vendor_archive(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    organization_id, vendor_id, _ = tenant
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    data = make_pdf()
    first = await upload(service, tenant, data, idempotency_key="original")
    async with tenant_session(async_session_factory, organization_id) as session:
        await session.execute(
            text("UPDATE vendors SET archived_at = now() WHERE id = :id"),
            {"id": vendor_id},
        )
    replay = await upload(service, tenant, data, idempotency_key="original")
    assert (replay.document_id, replay.version_id) == (
        first.document_id,
        first.version_id,
    )
    with pytest.raises(IntakeVendorUnavailable):
        await upload(service, tenant, make_pdf(2), idempotency_key="new-upload")


async def test_replacement_rejects_cross_tenant_and_archived_vendor(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    organization_id, vendor_id, user_id = tenant
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    first = await upload(service, tenant, make_pdf())
    with pytest.raises(IntakeDocumentUnavailable):
        await service.replace_document(
            document_tenants[1][0],
            first.document_id,
            document_tenants[1][2],
            idempotency_key="cross-tenant",
            source=BytesIO(make_pdf(2)),
            filename="replacement.pdf",
            declared_mime="application/pdf",
        )
    async with tenant_session(async_session_factory, organization_id) as session:
        await session.execute(
            text("UPDATE vendors SET archived_at = now() WHERE id = :id"),
            {"id": vendor_id},
        )
    with pytest.raises(IntakeVendorUnavailable):
        await service.replace_document(
            organization_id,
            first.document_id,
            user_id,
            idempotency_key="archived",
            source=BytesIO(make_pdf(2)),
            filename="replacement.pdf",
            declared_mime="application/pdf",
        )


async def test_upload_commits_version_audit_and_ready_outbox(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    tenant = document_tenants[0]
    organization_id = tenant[0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    data = make_pdf()
    receipt = await upload(service, tenant, data)
    assert receipt.finalized
    async with tenant_session(async_session_factory, organization_id) as session:
        record = await DocumentOutboxRepository(session).get_for_update(
            organization_id, receipt.outbox_id
        )
        assert record is not None
        outbox, version = record
        assert version.id == receipt.version_id and version.status == "uploaded"
        assert version.byte_size == len(data) and version.page_count == 1
        assert outbox.finalized_at is not None and outbox.status == "pending"
        assert outbox.payload == {
            "organization_id": str(organization_id),
            "document_version_id": str(version.id),
            "event_type": "document_version.uploaded",
        }
        assert (
            await session.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'document_version.uploaded'")
            )
            == 1
        )
        with storage.open(organization_id, version.object_key) as stored:
            assert stored.read() == data
        assert list(storage.list_temporary(organization_id)) == []
    assert not await service.finalize(document_tenants[1][0], receipt.outbox_id)
    assert await service.finalize(organization_id, receipt.outbox_id)


@pytest.mark.parametrize("after_promotion", [False, True])
async def test_promotion_failure_remains_retryable(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
    after_promotion: bool,
) -> None:
    class FailingStorage(LocalStorageBackend):
        fail = True

        def promote(
            self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
        ) -> None:
            if self.fail:
                self.fail = False
                if after_promotion:
                    super().promote(organization_id, temporary_key, final_key, sha256)
                raise OSError("simulated promotion failure")
            super().promote(organization_id, temporary_key, final_key, sha256)

    storage = FailingStorage(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    organization_id = document_tenants[0][0]
    receipt = await upload(service, document_tenants[0], make_pdf())
    assert not receipt.finalized
    async with tenant_session(async_session_factory, organization_id) as session:
        record = await DocumentOutboxRepository(session).get_for_update(
            organization_id, receipt.outbox_id
        )
        assert record is not None and record[0].finalized_at is None
        assert record[0].status == "pending" and record[1].status == "uploaded"
    assert (
        await service.cleanup_orphans(
            organization_id, older_than=datetime.now(UTC) + timedelta(seconds=1)
        )
        == 0
    )
    with pytest.raises(DBAPIError):
        async with tenant_session(async_session_factory, organization_id) as session:
            await session.execute(
                text("UPDATE document_outbox SET status = 'sent' WHERE id = :id"),
                {"id": receipt.outbox_id},
            )
    assert await service.reconcile_pending(document_tenants[1][0]) == 0
    assert await service.reconcile_pending(organization_id) == 1
    assert await service.reconcile_pending(organization_id) == 0
    assert await service.finalize(organization_id, receipt.outbox_id)
    assert list(storage.list_temporary(organization_id)) == []


@pytest.mark.parametrize("invalid_file", [True, False])
async def test_precommit_failures_remove_staging_and_roll_back(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
    invalid_file: bool,
) -> None:
    organization_id, vendor_id, _ = document_tenants[0]
    other_user_id = document_tenants[1][2]
    tenant = (organization_id, vendor_id, other_user_id)
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    with pytest.raises(MalformedDocument if invalid_file else DBAPIError):
        await upload(service, tenant, b"%PDF-invalid" if invalid_file else make_pdf())
    assert list(storage.list_temporary(organization_id)) == []
    async with tenant_session(async_session_factory, organization_id) as session:
        for statement in (
            "SELECT count(*) FROM documents",
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events WHERE action = 'document_version.uploaded'",
        ):
            assert await session.scalar(text(statement)) == 0


@pytest.mark.parametrize("fail_on_commit", [False, True])
async def test_audit_and_commit_failures_roll_back_everything(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
    fail_on_commit: bool,
) -> None:
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
            CREATE FUNCTION reject_test_upload() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected database failure'; END; $$
            """)
        )
        if fail_on_commit:
            await connection.execute(
                text("""
                CREATE CONSTRAINT TRIGGER reject_test_upload_trigger
                AFTER INSERT ON document_outbox DEFERRABLE INITIALLY DEFERRED
                FOR EACH ROW EXECUTE FUNCTION reject_test_upload()
                """)
            )
        else:
            await connection.execute(
                text("""
                CREATE TRIGGER reject_test_upload_trigger BEFORE INSERT ON audit_events
                FOR EACH ROW EXECUTE FUNCTION reject_test_upload()
                """)
            )
    organization_id = document_tenants[0][0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    with pytest.raises(DBAPIError, match="injected database failure"):
        await upload(service, document_tenants[0], make_pdf())
    assert list(storage.list_temporary(organization_id)) == []
    async with tenant_session(async_session_factory, organization_id) as session:
        for statement in (
            "SELECT count(*) FROM documents",
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events",
            "SELECT count(*) FROM idempotency_keys",
        ):
            assert await session.scalar(text(statement)) == 0


async def test_cleanup_protects_active_and_referenced_objects(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    organization_id, vendor_id, user_id = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    orphan = new_object_key(organization_id, temporary=True)
    locked = new_object_key(organization_id, temporary=True)
    referenced = new_object_key(organization_id, temporary=True)
    for key in (orphan, locked, referenced):
        storage.put(organization_id, key, BytesIO(b"test"))
    async with tenant_session(async_session_factory, organization_id) as session:
        repository = DocumentRepository(session)
        document = await repository.create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert document is not None
        assert await repository.append_version(
            organization_id,
            document.id,
            object_key=referenced,
            original_filename="file.pdf",
            content_type="application/pdf",
            byte_size=4,
            sha256="a" * 64,
            page_count=1,
            uploaded_by_user_id=user_id,
        )
    cutoff = datetime.now(UTC) + timedelta(seconds=1)
    async with tenant_session(async_session_factory, organization_id) as session:
        await DocumentOutboxRepository(session).lock_temporary_key(
            organization_id, locked, wait=True
        )
        assert await service.cleanup_orphans(organization_id, older_than=cutoff) == 1
        assert {key for key, _ in storage.list_temporary(organization_id)} == {
            locked,
            referenced,
        }
    assert await service.cleanup_orphans(organization_id, older_than=cutoff) == 1
    assert await service.cleanup_orphans(organization_id, older_than=cutoff) == 0
    assert {key for key, _ in storage.list_temporary(organization_id)} == {referenced}


async def test_cancelled_upload_waits_for_staging_and_cleans_up(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    started = threading.Event()
    release = threading.Event()

    class BlockedSource(BytesIO):
        def read(self, size: int = -1) -> bytes:
            started.set()
            if not release.wait(5):
                raise TimeoutError("test source was not released")
            return super().read(size)

    organization_id, vendor_id, user_id = document_tenants[0]
    storage = LocalStorageBackend(tmp_path)
    service = DocumentIntakeService(async_session_factory, storage)
    task = asyncio.create_task(
        service.upload_new_document(
            organization_id,
            vendor_id,
            user_id,
            idempotency_key=uuid4().hex,
            document_type=RequirementDocumentType.CONTRACT,
            custom_type_label=None,
            source=BlockedSource(make_pdf()),
            filename="file.pdf",
            declared_mime="application/pdf",
        )
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        cutoff = datetime.now(UTC) + timedelta(seconds=1)
        assert await service.cleanup_orphans(organization_id, older_than=cutoff) == 0
        assert len(list(storage.list_temporary(organization_id))) == 1
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(storage.list_temporary(organization_id)) == []
    async with tenant_session(async_session_factory, organization_id) as session:
        assert await session.scalar(text("SELECT count(*) FROM document_versions")) == 0


async def test_upload_concurrency_is_bounded(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()

    class ObservedSource(BytesIO):
        def __init__(self, *, first: bool) -> None:
            super().__init__(make_pdf())
            self.first = first

        def read(self, size: int = -1) -> bytes:
            if self.first:
                first_started.set()
                if not release_first.wait(5):
                    raise TimeoutError("first upload was not released")
            else:
                second_started.set()
            return super().read(size)

    service = DocumentIntakeService(
        async_session_factory, LocalStorageBackend(tmp_path), max_concurrent_uploads=1
    )

    async def perform(tenant: tuple[UUID, UUID, UUID], *, first: bool) -> None:
        await service.upload_new_document(
            *tenant,
            idempotency_key=uuid4().hex,
            document_type=RequirementDocumentType.CONTRACT,
            custom_type_label=None,
            source=ObservedSource(first=first),
            filename="file.pdf",
            declared_mime="application/pdf",
        )

    first_task = asyncio.create_task(perform(document_tenants[0], first=True))
    assert await asyncio.to_thread(first_started.wait, 5)
    second_task = asyncio.create_task(perform(document_tenants[1], first=False))
    try:
        assert not await asyncio.to_thread(second_started.wait, 0.1)
    finally:
        release_first.set()
    await asyncio.gather(first_task, second_task)
    assert second_started.is_set()


async def test_outbox_rls_fails_closed_and_blocks_cross_tenant_reference(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    tmp_path: Path,
) -> None:
    service = DocumentIntakeService(async_session_factory, LocalStorageBackend(tmp_path))
    receipt = await upload(service, document_tenants[0], make_pdf())
    organization_a, _, _ = document_tenants[0]
    organization_b, _, _ = document_tenants[1]
    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM document_outbox")) == 0
    async with tenant_session(async_session_factory, organization_b) as session:
        assert await session.scalar(text("SELECT count(*) FROM document_outbox")) == 0
    statement = text("""
        INSERT INTO document_outbox (organization_id, document_version_id, temporary_key, payload)
        VALUES (:organization_id, :version_id, :key, '{}'::jsonb)
        """)
    values = {
        "organization_id": organization_b,
        "version_id": receipt.version_id,
        "key": "other",
    }
    with pytest.raises(DBAPIError):
        async with tenant_session(async_session_factory, organization_b) as session:
            await session.execute(statement, values)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(statement, values)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with async_engine.begin() as connection:
            await connection.execute(statement, values)


def test_outbox_migration_upgrades_seeded_documents_and_downgrades(
    alembic_config, migrated_database_url: str, postgres_database_url: str
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f7b8c9d0e1f2")
    organization_id, user_id, vendor_id, document_id, version_id = (uuid4() for _ in range(5))

    async def seed_and_check(mode: str) -> None:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                if mode == "seed":
                    await connection.execute(
                        text(
                            "INSERT INTO organizations (id, name, domain) "
                            "VALUES (:id, 'Migration', 'migration.test')"
                        ),
                        {"id": organization_id},
                    )
                    await connection.execute(
                        text("""
                        INSERT INTO users (id, email, password_hash, first_name, last_name,
                            first_name_normalized, last_name_normalized)
                        VALUES (:id, 'migration@example.test', 'hash', 'Test', 'User',
                            'test', 'user')
                        """),
                        {"id": user_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO memberships (organization_id, user_id, role) "
                            "VALUES (:org, :user, 'admin')"
                        ),
                        {"org": organization_id, "user": user_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO vendors (id, organization_id, name, normalized_name) "
                            "VALUES (:id, :org, 'Vendor', 'vendor')"
                        ),
                        {"id": vendor_id, "org": organization_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO documents (id, organization_id, vendor_id, document_type) "
                            "VALUES (:id, :org, :vendor, 'contract')"
                        ),
                        {
                            "id": document_id,
                            "org": organization_id,
                            "vendor": vendor_id,
                        },
                    )
                    await connection.execute(
                        text("""
                        INSERT INTO document_versions (id, organization_id, document_id,
                            version_number, object_key, original_filename, content_type,
                            byte_size, sha256, uploaded_by_user_id)
                        VALUES (:id, :org, :document, 1, 'key', 'file.pdf', 'application/pdf',
                            1, :sha, :user)
                        """),
                        {
                            "id": version_id,
                            "org": organization_id,
                            "document": document_id,
                            "sha": "a" * 64,
                            "user": user_id,
                        },
                    )
                else:
                    assert (
                        await connection.scalar(
                            text("SELECT count(*) FROM document_versions WHERE id = :id"),
                            {"id": version_id},
                        )
                        == 1
                    )
                    exists = await connection.scalar(
                        text("SELECT to_regclass('document_outbox') IS NOT NULL")
                    )
                    assert exists is (mode == "upgraded")
                    if mode == "upgraded":
                        result = await connection.execute(
                            text("""
                            SELECT relrowsecurity, relforcerowsecurity FROM pg_class
                            WHERE oid = 'document_outbox'::regclass
                            """)
                        )
                        assert result.one() == (True, True)
        finally:
            await engine.dispose()

    asyncio.run(seed_and_check("seed"))
    command.upgrade(alembic_config, "head")
    asyncio.run(seed_and_check("upgraded"))
    command.downgrade(alembic_config, "f7b8c9d0e1f2")
    asyncio.run(seed_and_check("downgraded"))
