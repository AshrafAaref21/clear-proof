from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.tokens import create_access_token
from app.main import create_app

_JWT_KEY = "vendor-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def vendor_client(
    async_session_factory: async_sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ASGIApp, AsyncClient]]:
    monkeypatch.setenv("JWT_SIGNING_KEY", _JWT_KEY)
    get_settings.cache_clear()
    app = create_app()
    app.state.session_factory = async_session_factory
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client
    finally:
        get_settings.cache_clear()


async def test_vendor_read_endpoints_enforce_view_access_and_tenant_scope(
    vendor_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_client
    user_ids = (uuid4(), uuid4(), uuid4())
    organization_ids = (uuid4(), uuid4())
    vendor_ids = (uuid4(), uuid4(), uuid4())
    created_at = datetime.now(UTC)
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate(user_ids):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Vendor', 'Reader', 'vendor', 'reader'
                    )
                    """),
                {"id": user_id, "email": f"vendor-reader{index}@example.test"},
            )
        for index, organization_id in enumerate(organization_ids):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Vendor endpoint org {index}",
                    "domain": f"vendor-endpoint-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :user_id, 'read_only')
                """),
            {"organization_id": organization_ids[0], "user_id": user_ids[0]},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :user_id, 'admin')
                """),
            {"organization_id": organization_ids[1], "user_id": user_ids[1]},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role, is_active)
                VALUES (:organization_id, :user_id, 'admin', false)
                """),
            {"organization_id": organization_ids[0], "user_id": user_ids[2]},
        )
        for vendor_id, organization_id, name, normalized_name, archived_at in (
            (
                vendor_ids[0],
                organization_ids[0],
                "Northwind Services",
                "northwind services",
                None,
            ),
            (
                vendor_ids[1],
                organization_ids[0],
                "Archived Supplier",
                "archived supplier",
                created_at,
            ),
            (
                vendor_ids[2],
                organization_ids[1],
                "Contoso Hidden",
                "contoso hidden",
                None,
            ),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name,
                        created_at, archived_at
                    ) VALUES (
                        :id, :organization_id, :name, :normalized_name,
                        :created_at, :archived_at
                    )
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": normalized_name,
                    "created_at": created_at + timedelta(seconds=vendor_ids.index(vendor_id)),
                    "archived_at": archived_at,
                },
            )

    read_only_headers = {"Authorization": f"Bearer {create_access_token(user_ids[0], 0)}"}
    first_page = await client.get(
        "/api/v1/vendors",
        params={"q": "NORTHWIND", "limit": 1},
        headers=read_only_headers,
    )
    assert first_page.status_code == 200
    first_body = first_page.json()
    assert [item["id"] for item in first_body["items"]] == [str(vendor_ids[0])]
    assert first_body["next_cursor"] is None

    archived_list = await client.get("/api/v1/vendors", headers=read_only_headers)
    assert archived_list.status_code == 200
    assert str(vendor_ids[1]) not in {item["id"] for item in archived_list.json()["items"]}

    archived_detail = await client.get(
        f"/api/v1/vendors/{vendor_ids[1]}", headers=read_only_headers
    )
    assert archived_detail.status_code == 200
    assert archived_detail.json()["archived_at"] is not None

    archived_list_included = await client.get(
        "/api/v1/vendors",
        params={"include_archived": "true"},
        headers=read_only_headers,
    )
    assert archived_list_included.status_code == 200
    assert str(vendor_ids[1]) in {item["id"] for item in archived_list_included.json()["items"]}

    cross_tenant_detail = await client.get(
        f"/api/v1/vendors/{vendor_ids[2]}", headers=read_only_headers
    )
    assert cross_tenant_detail.status_code == 404

    inactive_headers = {"Authorization": f"Bearer {create_access_token(user_ids[2], 0)}"}
    inactive_response = await client.get("/api/v1/vendors", headers=inactive_headers)
    assert inactive_response.status_code == 403


async def test_vendor_list_endpoint_rejects_invalid_and_cross_tenant_cursors(
    vendor_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_client
    user_ids = (uuid4(), uuid4())
    organization_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, (user_id, organization_id) in enumerate(
            zip(user_ids, organization_ids, strict=True)
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Cursor', 'Reader', 'cursor', 'reader'
                    )
                    """),
                {"id": user_id, "email": f"cursor-vendor{index}@example.test"},
            )
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Vendor cursor org {index}",
                    "domain": f"vendor-cursor-{index}.example.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO memberships (organization_id, user_id, role)
                    VALUES (:organization_id, :user_id, 'read_only')
                    """),
                {"organization_id": organization_id, "user_id": user_id},
            )

    token = create_access_token(user_ids[0], 0)
    invalid_cursor = await client.get(
        "/api/v1/vendors?limit=10&cursor=invalid",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert invalid_cursor.status_code == 400
    assert invalid_cursor.json()["type"] == "urn:clearproof:problem:invalid-cursor"


async def test_vendor_create_is_normalized_audited_and_idempotent(
    vendor_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_client
    admin_id, reader_id, organization_id = uuid4(), uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for user_id, email in (
            (admin_id, "vendor-create-admin@example.test"),
            (reader_id, "vendor-create-reader@example.test"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Vendor', 'User', 'vendor', 'user'
                    )
                    """),
                {"id": user_id, "email": email},
            )
        await connection.execute(
            text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
            {
                "id": organization_id,
                "name": "Vendor create org",
                "domain": "vendor-create.example.test",
            },
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :reader_id, 'read_only')
                """),
            {
                "organization_id": organization_id,
                "admin_id": admin_id,
                "reader_id": reader_id,
            },
        )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_id, 0)}",
        "Idempotency-Key": "vendor-create-1",
    }
    payload = {
        "name": "  Acme Ltd  ",
        "legal_name": "  Acme Holdings  ",
        "website": "https://Acme.example.test",
        "external_reference": "  Ref-Case  ",
        "notes": "Onboarded for testing",
    }
    created = await client.post("/api/v1/vendors", json=payload, headers=admin_headers)
    assert created.status_code == 201
    created_body = created.json()
    assert created_body["name"] == "Acme Ltd"
    assert created_body["legal_name"] == "Acme Holdings"
    assert created_body["website"].startswith("https://acme.example.test")
    assert created_body["external_reference"] == "Ref-Case"
    assert created_body["organization_id"] == str(organization_id)

    replay = await client.post("/api/v1/vendors", json=payload, headers=admin_headers)
    assert replay.status_code == 201
    assert replay.json() == created_body

    mismatched_replay = await client.post(
        "/api/v1/vendors",
        json={**payload, "name": "Different name"},
        headers=admin_headers,
    )
    assert mismatched_replay.status_code == 409
    assert mismatched_replay.json()["type"] == ("urn:clearproof:problem:idempotency-key-conflict")

    duplicate_name = await client.post(
        "/api/v1/vendors",
        json={**payload, "name": "acme ltd", "external_reference": "different-ref"},
        headers={**admin_headers, "Idempotency-Key": "vendor-create-duplicate-name"},
    )
    assert duplicate_name.status_code == 409
    assert duplicate_name.json()["type"] == "urn:clearproof:problem:duplicate-vendor"

    duplicate_reference = await client.post(
        "/api/v1/vendors",
        json={**payload, "name": "Second Vendor"},
        headers={**admin_headers, "Idempotency-Key": "vendor-create-duplicate-ref"},
    )
    assert duplicate_reference.status_code == 409
    assert duplicate_reference.json()["type"] == "urn:clearproof:problem:duplicate-vendor"

    read_only_response = await client.post(
        "/api/v1/vendors",
        json={"name": "Forbidden Vendor"},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_id, 0)}",
            "Idempotency-Key": "vendor-create-read-only",
        },
    )
    assert read_only_response.status_code == 403

    tenant_override_response = await client.post(
        "/api/v1/vendors",
        json={"name": "Tenant Override", "organization_id": str(uuid4())},
        headers={**admin_headers, "Idempotency-Key": "vendor-create-tenant-override"},
    )
    assert tenant_override_response.status_code == 422

    invalid_website_response = await client.post(
        "/api/v1/vendors",
        json={"name": "Invalid Website", "website": "not-a-url"},
        headers={**admin_headers, "Idempotency-Key": "vendor-create-invalid-website"},
    )
    assert invalid_website_response.status_code == 422

    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM vendors
                WHERE organization_id = :organization_id
                """),
                {"organization_id": organization_id},
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id AND action = 'vendor.created'
                """),
                {"organization_id": organization_id},
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id AND action = 'vendors.create'
                """),
                {"organization_id": organization_id},
            )
            == 1
        )


async def test_vendor_patch_is_partial_audited_and_idempotent(
    vendor_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_client
    admin_id, reader_id = uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    vendor_ids = (uuid4(), uuid4(), uuid4(), uuid4())
    archived_at = datetime.now(UTC)
    async with migration_engine.begin() as connection:
        for user_id, email in (
            (admin_id, "vendor-update-admin@example.test"),
            (reader_id, "vendor-update-reader@example.test"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Vendor', 'Updater', 'vendor', 'updater'
                    )
                    """),
                {"id": user_id, "email": email},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Vendor update org {index}",
                    "domain": f"vendor-update-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :reader_id, 'read_only')
                """),
            {
                "organization_id": organization_a,
                "admin_id": admin_id,
                "reader_id": reader_id,
            },
        )
        vendor_seed = (
            (
                vendor_ids[0],
                organization_a,
                "Original Vendor",
                "original vendor",
                "Ref-Old",
                None,
            ),
            (
                vendor_ids[1],
                organization_a,
                "Occupied Vendor",
                "occupied vendor",
                "Ref-Occupied",
                None,
            ),
            (
                vendor_ids[2],
                organization_a,
                "Archived Vendor",
                "archived vendor",
                None,
                archived_at,
            ),
            (
                vendor_ids[3],
                organization_b,
                "Other Org Vendor",
                "other org vendor",
                None,
                None,
            ),
        )
        for (
            vendor_id,
            organization_id,
            name,
            normalized_name,
            reference,
            archive_time,
        ) in vendor_seed:
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name, legal_name,
                        website, external_reference, notes, archived_at
                    ) VALUES (
                        :id, :organization_id, :name, :normalized_name, 'Original Legal',
                        'https://original.example.test', :external_reference,
                        'Original notes', :archived_at
                    )
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": normalized_name,
                    "external_reference": reference,
                    "archived_at": archive_time,
                },
            )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_id, 0)}",
        "Idempotency-Key": "vendor-update-1",
    }
    first_payload = {"legal_name": None, "notes": "Updated notes"}
    updated = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json=first_payload,
        headers=admin_headers,
    )
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["name"] == "Original Vendor"
    assert updated_body["legal_name"] is None
    assert updated_body["website"] == "https://original.example.test"
    assert updated_body["external_reference"] == "Ref-Old"
    assert updated_body["notes"] == "Updated notes"

    replay = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json=first_payload,
        headers=admin_headers,
    )
    assert replay.status_code == 200
    assert replay.json() == updated_body

    mismatched_replay = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json={"notes": "Different notes"},
        headers=admin_headers,
    )
    assert mismatched_replay.status_code == 409
    assert mismatched_replay.json()["type"] == ("urn:clearproof:problem:idempotency-key-conflict")

    normalized_update = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json={"name": "  Renamed Vendor  ", "external_reference": "  Ref-New  "},
        headers={**admin_headers, "Idempotency-Key": "vendor-update-2"},
    )
    assert normalized_update.status_code == 200
    assert normalized_update.json()["name"] == "Renamed Vendor"
    assert normalized_update.json()["external_reference"] == "Ref-New"

    duplicate_name = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json={"name": " occupied vendor "},
        headers={**admin_headers, "Idempotency-Key": "vendor-update-duplicate-name"},
    )
    assert duplicate_name.status_code == 409
    assert duplicate_name.json()["type"] == "urn:clearproof:problem:duplicate-vendor"

    duplicate_reference = await client.patch(
        f"/api/v1/vendors/{vendor_ids[0]}",
        json={"external_reference": "Ref-Occupied"},
        headers={
            **admin_headers,
            "Idempotency-Key": "vendor-update-duplicate-reference",
        },
    )
    assert duplicate_reference.status_code == 409

    archived_update = await client.patch(
        f"/api/v1/vendors/{vendor_ids[2]}",
        json={"notes": "Cannot change while archived"},
        headers={**admin_headers, "Idempotency-Key": "vendor-update-archived"},
    )
    assert archived_update.status_code == 409

    cross_tenant_update = await client.patch(
        f"/api/v1/vendors/{vendor_ids[3]}",
        json={"notes": "Cross tenant"},
        headers={**admin_headers, "Idempotency-Key": "vendor-update-cross-tenant"},
    )
    assert cross_tenant_update.status_code == 404

    read_only_update = await client.patch(
        f"/api/v1/vendors/{vendor_ids[1]}",
        json={"notes": "Forbidden"},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_id, 0)}",
            "Idempotency-Key": "vendor-update-read-only",
        },
    )
    assert read_only_update.status_code == 403

    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id AND action = 'vendor.updated'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id AND action = 'vendors.update'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )


async def test_vendor_archive_permissions_audit_and_idempotency(
    vendor_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_client
    user_ids = tuple(uuid4() for _ in range(5))
    organization_a, organization_b = uuid4(), uuid4()
    vendor_ids = tuple(uuid4() for _ in range(5))
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate(user_ids):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Archive', 'Tester', 'archive', 'tester'
                    )
                    """),
                {"id": user_id, "email": f"archive-user{index}@example.test"},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Vendor archive org {index}",
                    "domain": f"vendor-archive-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (
                    organization_id, user_id, role, can_archive
                ) VALUES
                    (:organization_id, :admin_id, 'admin', false),
                    (:organization_id, :granted_id, 'compliance_officer', true),
                    (:organization_id, :denied_id, 'compliance_officer', false),
                    (:organization_id, :reader_id, 'read_only', false),
                    (:other_organization_id, :other_admin_id, 'admin', false)
                """),
            {
                "organization_id": organization_a,
                "admin_id": user_ids[0],
                "granted_id": user_ids[1],
                "denied_id": user_ids[2],
                "reader_id": user_ids[3],
                "other_organization_id": organization_b,
                "other_admin_id": user_ids[4],
            },
        )
        for index, (vendor_id, organization_id) in enumerate(
            [
                *((vendor_id, organization_a) for vendor_id in vendor_ids[:4]),
                (vendor_ids[4], organization_b),
            ]
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (id, organization_id, name, normalized_name)
                    VALUES (:id, :organization_id, :name, :normalized_name)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": f"Archive Vendor {index}",
                    "normalized_name": f"archive vendor {index}",
                },
            )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(user_ids[0], 0)}",
        "Idempotency-Key": "vendor-archive-1",
    }
    archive_path = f"/api/v1/vendors/{vendor_ids[0]}/archive"
    archived = await client.post(archive_path, headers=admin_headers)
    assert archived.status_code == 200
    archived_body = archived.json()
    assert archived_body["archived_at"] is not None

    replay = await client.post(archive_path, headers=admin_headers)
    assert replay.status_code == 200
    assert replay.json() == archived_body

    repeated_archive = await client.post(
        archive_path,
        headers={**admin_headers, "Idempotency-Key": "vendor-archive-repeat"},
    )
    assert repeated_archive.status_code == 200
    assert repeated_archive.json() == archived_body

    granted_headers = {
        "Authorization": f"Bearer {create_access_token(user_ids[1], 0)}",
        "Idempotency-Key": "vendor-archive-compliance-granted",
    }
    granted_archive = await client.post(
        f"/api/v1/vendors/{vendor_ids[1]}/archive",
        headers=granted_headers,
    )
    assert granted_archive.status_code == 200

    denied_archive = await client.post(
        f"/api/v1/vendors/{vendor_ids[2]}/archive",
        headers={
            "Authorization": f"Bearer {create_access_token(user_ids[2], 0)}",
            "Idempotency-Key": "vendor-archive-compliance-denied",
        },
    )
    assert denied_archive.status_code == 403

    read_only_archive = await client.post(
        f"/api/v1/vendors/{vendor_ids[3]}/archive",
        headers={
            "Authorization": f"Bearer {create_access_token(user_ids[3], 0)}",
            "Idempotency-Key": "vendor-archive-read-only",
        },
    )
    assert read_only_archive.status_code == 403

    cross_tenant_archive = await client.post(
        f"/api/v1/vendors/{vendor_ids[4]}/archive",
        headers={**admin_headers, "Idempotency-Key": "vendor-archive-cross-tenant"},
    )
    assert cross_tenant_archive.status_code == 404

    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM vendors
                WHERE id IN (:vendor_a, :vendor_b) AND archived_at IS NOT NULL
                """),
                {"vendor_a": vendor_ids[0], "vendor_b": vendor_ids[1]},
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id AND action = 'vendor.archived'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id AND action = 'vendors.archive'
                """),
                {"organization_id": organization_a},
            )
            == 3
        )

    restore_headers = {
        "Authorization": admin_headers["Authorization"],
        "Idempotency-Key": "vendor-restore-1",
    }
    restore_path = f"/api/v1/vendors/{vendor_ids[0]}/restore"
    restored = await client.post(restore_path, headers=restore_headers)
    assert restored.status_code == 200
    restored_body = restored.json()
    assert restored_body["archived_at"] is None

    restore_replay = await client.post(restore_path, headers=restore_headers)
    assert restore_replay.status_code == 200
    assert restore_replay.json() == restored_body

    repeated_restore = await client.post(
        restore_path,
        headers={**restore_headers, "Idempotency-Key": "vendor-restore-repeat"},
    )
    assert repeated_restore.status_code == 200
    assert repeated_restore.json() == restored_body

    granted_restore = await client.post(
        f"/api/v1/vendors/{vendor_ids[1]}/restore",
        headers={
            "Authorization": f"Bearer {create_access_token(user_ids[1], 0)}",
            "Idempotency-Key": "vendor-restore-compliance-granted",
        },
    )
    assert granted_restore.status_code == 200
    assert granted_restore.json()["archived_at"] is None

    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id AND action = 'vendor.restored'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id AND action = 'vendors.restore'
                """),
                {"organization_id": organization_a},
            )
            == 3
        )
