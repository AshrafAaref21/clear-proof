import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.pagination import InvalidCursor
from app.db.session import tenant_session
from app.models.requirements import RequirementDocumentType
from app.repositories.documents import DocumentRepository


@pytest.fixture
async def document_tenants(
    migration_engine: AsyncEngine,
) -> list[tuple[UUID, UUID, UUID]]:
    tenants = []
    async with migration_engine.begin() as connection:
        for index in range(2):
            organization_id, vendor_id, user_id = uuid4(), uuid4(), uuid4()
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Documents {index}",
                    "domain": f"docs{index}.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO users (id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized)
                    VALUES (:id, :email, 'hash', 'Test', 'User', 'test', 'user')
                    """),
                {"id": user_id, "email": f"docs{index}@example.test"},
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
            tenants.append((organization_id, vendor_id, user_id))
    return tenants


async def add_version(
    repository: DocumentRepository,
    organization_id: UUID,
    document_id: UUID,
    user_id: UUID,
):
    return await repository.append_version(
        organization_id,
        document_id,
        object_key=f"{organization_id}/{uuid4()}",
        original_filename="document.pdf",
        content_type="application/pdf",
        byte_size=10,
        sha256="a" * 64,
        page_count=1,
        uploaded_by_user_id=user_id,
    )


async def test_version_history_cursor_is_document_and_tenant_scoped(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    organization_id, vendor_id, user_id = document_tenants[0]
    async with tenant_session(async_session_factory, organization_id) as session:
        repository = DocumentRepository(session)
        document = await repository.create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert document is not None
        for _ in range(3):
            assert await add_version(repository, organization_id, document.id, user_id)
        page, cursor = await repository.list_versions(
            organization_id, document.id, limit=2, cursor=None
        )
        assert [version.version_number for version in page] == [3, 2]
        assert cursor is not None
        page, next_cursor = await repository.list_versions(
            organization_id, document.id, limit=2, cursor=cursor
        )
        assert [version.version_number for version in page] == [1]
        assert next_cursor is None
        with pytest.raises(InvalidCursor):
            await repository.list_versions(organization_id, uuid4(), limit=2, cursor=cursor)
        with pytest.raises(InvalidCursor):
            await repository.list_versions(uuid4(), document.id, limit=2, cursor=cursor)


async def test_duplicate_lookup_is_vendor_scoped_and_includes_archived_versions(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    organization_a, vendor_a, user_a = document_tenants[0]
    organization_b, vendor_b, user_b = document_tenants[1]
    version_ids = []
    async with tenant_session(async_session_factory, organization_a) as session:
        repository = DocumentRepository(session)
        for document_type in (
            RequirementDocumentType.CONTRACT,
            RequirementDocumentType.TAX_FORM,
        ):
            document = await repository.create(
                organization_a, vendor_id=vendor_a, document_type=document_type
            )
            assert document is not None
            version = await add_version(repository, organization_a, document.id, user_a)
            assert version is not None
            version_ids.append(version.id)
        await session.execute(
            text("UPDATE document_versions SET archived_at = now() WHERE id = :id"),
            {"id": version_ids[0]},
        )
        other_vendor = uuid4()
        await session.execute(
            text(
                "INSERT INTO vendors (id, organization_id, name, normalized_name) "
                "VALUES (:id, :org, 'Other vendor', 'other vendor')"
            ),
            {"id": other_vendor, "org": organization_a},
        )
        document = await repository.create(
            organization_a,
            vendor_id=other_vendor,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert document is not None
        assert await add_version(repository, organization_a, document.id, user_a)
        duplicates = await repository.find_duplicates(organization_a, vendor_a, "a" * 64)
        assert {version.id for version in duplicates} == set(version_ids)

    async with tenant_session(async_session_factory, organization_b) as session:
        repository = DocumentRepository(session)
        document = await repository.create(
            organization_b,
            vendor_id=vendor_b,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert document is not None
        version = await add_version(repository, organization_b, document.id, user_b)
        assert version is not None
        duplicates = await repository.find_duplicates(organization_b, vendor_b, "a" * 64)
        assert [item.id for item in duplicates] == [version.id]
        assert await repository.find_duplicates(organization_b, vendor_a, "a" * 64) == []


async def test_slots_validate_and_normalize_labels(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    organization_id, vendor_id, _ = document_tenants[0]
    async with tenant_session(async_session_factory, organization_id) as session:
        repository = DocumentRepository(session)
        assert await repository.create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert (
            await repository.create(
                organization_id,
                vendor_id=vendor_id,
                document_type=RequirementDocumentType.CONTRACT,
            )
            is None
        )
        first = await repository.create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.OTHER,
            custom_type_label="  Security Review  ",
        )
        assert first is not None
        assert first.custom_type_label == "Security Review"
        assert first.normalized_custom_type_label == "security review"
        assert (
            await repository.create(
                organization_id,
                vendor_id=vendor_id,
                document_type=RequirementDocumentType.OTHER,
                custom_type_label="security REVIEW",
            )
            is None
        )
        assert await repository.create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.OTHER,
            custom_type_label="Another label",
        )
        for document_type, label in (
            (RequirementDocumentType.OTHER, None),
            (RequirementDocumentType.OTHER, "   "),
            (RequirementDocumentType.CONTRACT, "label"),
        ):
            with pytest.raises(ValueError):
                await repository.create(
                    organization_id,
                    vendor_id=vendor_id,
                    document_type=document_type,
                    custom_type_label=label,
                )


async def test_versions_are_serialized_and_current_falls_back(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    organization_id, vendor_id, user_id = document_tenants[0]
    async with tenant_session(async_session_factory, organization_id) as session:
        document = await DocumentRepository(session).create(
            organization_id,
            vendor_id=vendor_id,
            document_type=RequirementDocumentType.CONTRACT,
        )
        assert document is not None
        document_id = document.id

    first_inserted = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()

    async def append(*, hold: bool = False, signal: bool = False) -> int:
        async with tenant_session(async_session_factory, organization_id) as session:
            if signal:
                second_started.set()
            version = await add_version(
                DocumentRepository(session), organization_id, document_id, user_id
            )
            assert version is not None
            assert version.status == "uploaded"
            if hold:
                first_inserted.set()
                await release_first.wait()
            return version.version_number

    first_task = asyncio.create_task(append(hold=True))
    await first_inserted.wait()
    second_task = asyncio.create_task(append(signal=True))
    await second_started.wait()
    try:
        completed, _ = await asyncio.wait({second_task}, timeout=0.1)
    finally:
        release_first.set()
    assert await asyncio.gather(first_task, second_task) == [1, 2]
    assert not completed
    async with tenant_session(async_session_factory, organization_id) as session:
        repository = DocumentRepository(session)
        current = await repository.get_current_version(organization_id, document_id)
        assert current is not None and current.version_number == 2
        await session.execute(
            text("UPDATE document_versions SET archived_at = now() WHERE id = :id"),
            {"id": current.id},
        )
        current = await repository.get_current_version(organization_id, document_id)
        assert current is not None and current.version_number == 1
    assert await append() == 3

    async with tenant_session(async_session_factory, organization_id) as session:
        await session.execute(
            text("UPDATE document_versions SET archived_at = now() WHERE document_id = :id"),
            {"id": document_id},
        )
        assert (
            await DocumentRepository(session).get_current_version(organization_id, document_id)
            is None
        )


async def test_documents_and_versions_rls_and_immutability(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    document_ids = []
    version_ids = []
    for organization_id, vendor_id, user_id in document_tenants:
        async with tenant_session(async_session_factory, organization_id) as session:
            repository = DocumentRepository(session)
            document = await repository.create(
                organization_id,
                vendor_id=vendor_id,
                document_type=RequirementDocumentType.CONTRACT,
            )
            assert document is not None
            version = await add_version(repository, organization_id, document.id, user_id)
            assert version is not None
            document_ids.append(document.id)
            version_ids.append(version.id)

    organization_a, vendor_a, user_a = document_tenants[0]
    organization_b, vendor_b, user_b = document_tenants[1]
    count_queries = (
        text("SELECT count(*) FROM documents"),
        text("SELECT count(*) FROM document_versions"),
    )
    async with async_engine.connect() as connection:
        for count_query in count_queries:
            assert await connection.scalar(count_query) == 0
        for statement, row_id in (
            ("UPDATE documents SET id = id WHERE id = :id", document_ids[0]),
            (
                "UPDATE document_versions SET status = 'uploaded' WHERE id = :id",
                version_ids[0],
            ),
        ):
            result = await connection.execute(text(statement), {"id": row_id})
            assert result.rowcount == 0

    async with tenant_session(async_session_factory, organization_a) as session:
        repository = DocumentRepository(session)
        assert await repository.get_by_id(organization_a, document_ids[1]) is None
        assert await repository.get_current_version(organization_a, document_ids[1]) is None
        assert await add_version(repository, organization_a, document_ids[1], user_a) is None
        for count_query in count_queries:
            assert await session.scalar(count_query) == 1
        result = await session.execute(
            text("UPDATE document_versions SET archived_at = now() WHERE id = :id"),
            {"id": version_ids[1]},
        )
        assert result.rowcount == 0
        result = await session.execute(
            text("UPDATE documents SET id = id WHERE id = :id"), {"id": document_ids[1]}
        )
        assert result.rowcount == 0

    statements = [
        (
            "INSERT INTO documents (organization_id, vendor_id, document_type) "
            "VALUES (:org, :vendor, 'contract')",
            {"org": organization_b, "vendor": vendor_b},
        ),
        (
            "INSERT INTO document_versions (organization_id, document_id, version_number, "
            "object_key, original_filename, content_type, byte_size, sha256, uploaded_by_user_id) "
            "VALUES (:org, :document, 3, 'key', 'file.pdf', 'application/pdf', 1, :sha, :user)",
            {
                "org": organization_b,
                "document": document_ids[1],
                "sha": "b" * 64,
                "user": user_b,
            },
        ),
    ]
    for statement, values in statements:
        with pytest.raises(DBAPIError, match="row-level security"):
            async with async_engine.begin() as connection:
                await connection.execute(text(statement), values)
        with pytest.raises(DBAPIError, match="row-level security"):
            async with tenant_session(async_session_factory, organization_a) as session:
                await session.execute(text(statement), values)

    for statement, values in (
        (
            "INSERT INTO documents (organization_id, vendor_id, document_type) "
            "VALUES (:org, :vendor, 'other')",
            {"org": organization_a, "vendor": vendor_a},
        ),
        (
            "INSERT INTO documents (organization_id, vendor_id, document_type) "
            "VALUES (:org, :vendor, 'tax_form')",
            {"org": organization_a, "vendor": vendor_b},
        ),
        (
            "INSERT INTO document_versions (organization_id, document_id, version_number, "
            "object_key, original_filename, content_type, byte_size, sha256, uploaded_by_user_id) "
            "VALUES (:org, :document, 3, 'key', 'file.pdf', 'application/pdf', 1, :sha, :user)",
            {
                "org": organization_a,
                "document": document_ids[0],
                "sha": "b" * 64,
                "user": user_b,
            },
        ),
    ):
        with pytest.raises(DBAPIError):
            async with tenant_session(async_session_factory, organization_a) as session:
                await session.execute(text(statement), values)

    for statement in (
        "UPDATE documents SET id = id WHERE id = :id",
        "UPDATE document_versions SET object_key = 'changed' WHERE id = :id",
        "DELETE FROM document_versions WHERE id = :id",
    ):
        target_id = document_ids[0] if "documents SET" in statement else version_ids[0]
        with pytest.raises(DBAPIError):
            async with tenant_session(async_session_factory, organization_a) as session:
                await session.execute(text(statement), {"id": target_id})


async def test_version_constraints_and_cross_tenant_document_fk(
    async_session_factory: async_sessionmaker[AsyncSession],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    organization_a, vendor_a, user_a = document_tenants[0]
    organization_b, vendor_b, _ = document_tenants[1]
    document_ids = []
    for organization_id, vendor_id in (
        (organization_a, vendor_a),
        (organization_b, vendor_b),
    ):
        async with tenant_session(async_session_factory, organization_id) as session:
            document = await DocumentRepository(session).create(
                organization_id,
                vendor_id=vendor_id,
                document_type=RequirementDocumentType.CONTRACT,
            )
            assert document is not None
            document_ids.append(document.id)
            if organization_id == organization_a:
                assert await add_version(
                    DocumentRepository(session), organization_id, document.id, user_a
                )

    insert_version = text("""
        INSERT INTO document_versions (organization_id, document_id, version_number,
            object_key, original_filename, content_type, byte_size, sha256,
            page_count, uploaded_by_user_id)
        VALUES (:org, :document, :number, 'key', 'file.pdf', 'application/pdf',
            :size, :sha, :pages, :user)
        """)
    values = {
        "org": organization_a,
        "document": document_ids[0],
        "number": 1,
        "size": 1,
        "sha": "b" * 64,
        "pages": 1,
        "user": user_a,
    }
    for changed in (
        {},
        {"number": 0},
        {"number": 2, "size": 0},
        {"number": 2, "pages": 0},
        {"number": 2, "document": document_ids[1]},
    ):
        with pytest.raises(DBAPIError):
            async with tenant_session(async_session_factory, organization_a) as session:
                await session.execute(insert_version, {**values, **changed})
