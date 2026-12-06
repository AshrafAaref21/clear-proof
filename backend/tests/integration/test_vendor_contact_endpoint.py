from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.tokens import create_access_token
from app.main import create_app

_JWT_KEY = "vendor-contact-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def vendor_contact_client(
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


async def test_vendor_contact_list_filters_paginates_and_scopes_tenant(
    vendor_contact_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_contact_client
    user_ids = (uuid4(), uuid4(), uuid4())
    organization_a, organization_b = uuid4(), uuid4()
    vendor_a, vendor_other, vendor_b = uuid4(), uuid4(), uuid4()
    contact_ids = (uuid4(), uuid4(), uuid4(), uuid4(), uuid4())
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)

    async with migration_engine.begin() as connection:
        for index, user_id in enumerate(user_ids):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Contact', 'Reader', 'contact', 'reader'
                    )
                    """),
                {"id": user_id, "email": f"contact-reader{index}@example.test"},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Vendor contact endpoint org {index}",
                    "domain": f"vendor-contact-endpoint-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role, is_active)
                VALUES (:organization_id, :reader_id, 'read_only', true),
                       (:organization_id, :inactive_id, 'admin', false),
                       (:other_organization_id, :other_reader_id, 'read_only', true)
                """),
            {
                "organization_id": organization_a,
                "reader_id": user_ids[0],
                "inactive_id": user_ids[1],
                "other_organization_id": organization_b,
                "other_reader_id": user_ids[2],
            },
        )
        for vendor_id, organization_id, name, normalized_name in (
            (vendor_a, organization_a, "Contact Vendor A", "contact vendor a"),
            (vendor_other, organization_a, "Other Vendor A", "other vendor a"),
            (vendor_b, organization_b, "Contact Vendor B", "contact vendor b"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (id, organization_id, name, normalized_name)
                    VALUES (:id, :organization_id, :name, :normalized_name)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": normalized_name,
                },
            )

        contact_rows = (
            (
                contact_ids[0],
                organization_a,
                vendor_a,
                "Old",
                None,
                timestamp + timedelta(seconds=1),
            ),
            (
                contact_ids[1],
                organization_a,
                vendor_a,
                "New",
                None,
                timestamp + timedelta(seconds=2),
            ),
            (
                contact_ids[2],
                organization_a,
                vendor_a,
                "Historical",
                timestamp + timedelta(seconds=3),
                timestamp,
            ),
            (
                contact_ids[3],
                organization_a,
                vendor_other,
                "Other vendor",
                None,
                timestamp + timedelta(seconds=4),
            ),
            (
                contact_ids[4],
                organization_b,
                vendor_b,
                "Other tenant",
                None,
                timestamp + timedelta(seconds=5),
            ),
        )
        for (
            contact_id,
            organization_id,
            vendor_id,
            first_name,
            deactivated_at,
            created_at,
        ) in contact_rows:
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        id, organization_id, vendor_id, first_name, last_name,
                        email, created_at, deactivated_at
                    ) VALUES (
                        :id, :organization_id, :vendor_id, :first_name, 'Reader',
                        :email, :created_at, :deactivated_at
                    )
                    """),
                {
                    "id": contact_id,
                    "organization_id": organization_id,
                    "vendor_id": vendor_id,
                    "first_name": first_name,
                    "email": f"{first_name.casefold().replace(' ', '-')}@example.test",
                    "created_at": created_at,
                    "deactivated_at": deactivated_at,
                },
            )

    reader_headers = {"Authorization": f"Bearer {create_access_token(user_ids[0], 0)}"}
    first_page = await client.get(
        f"/api/v1/vendors/{vendor_a}/contacts",
        params={"limit": 1},
        headers=reader_headers,
    )
    assert first_page.status_code == 200
    first_body = first_page.json()
    assert [item["id"] for item in first_body["items"]] == [str(contact_ids[1])]
    assert first_body["next_cursor"] is not None

    second_page = await client.get(
        f"/api/v1/vendors/{vendor_a}/contacts",
        params={"limit": 1, "cursor": first_body["next_cursor"]},
        headers=reader_headers,
    )
    assert second_page.status_code == 200
    assert [item["id"] for item in second_page.json()["items"]] == [str(contact_ids[0])]
    assert second_page.json()["next_cursor"] is None

    history = await client.get(
        f"/api/v1/vendors/{vendor_a}/contacts",
        params={"include_deactivated": "true", "limit": 10},
        headers=reader_headers,
    )
    assert history.status_code == 200
    assert [item["id"] for item in history.json()["items"]] == [
        str(contact_ids[1]),
        str(contact_ids[0]),
        str(contact_ids[2]),
    ]
    assert history.json()["items"][2]["deactivated_at"] is not None

    missing_vendor = await client.get(
        f"/api/v1/vendors/{vendor_b}/contacts", headers=reader_headers
    )
    assert missing_vendor.status_code == 404

    other_vendor_cursor = await client.get(
        f"/api/v1/vendors/{vendor_other}/contacts",
        params={"cursor": first_body["next_cursor"]},
        headers=reader_headers,
    )
    assert other_vendor_cursor.status_code == 400
    assert other_vendor_cursor.json()["type"] == "urn:clearproof:problem:invalid-cursor"

    invalid_cursor = await client.get(
        f"/api/v1/vendors/{vendor_a}/contacts?cursor=invalid",
        headers=reader_headers,
    )
    assert invalid_cursor.status_code == 400

    inactive_headers = {"Authorization": f"Bearer {create_access_token(user_ids[1], 0)}"}
    forbidden_history = await client.get(
        f"/api/v1/vendors/{vendor_a}/contacts?include_deactivated=true",
        headers=inactive_headers,
    )
    assert forbidden_history.status_code == 403


async def test_vendor_contact_create_validates_primary_replay_and_tenant_scope(
    vendor_contact_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_contact_client
    admin_id, reader_id = uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    vendor_a, archived_vendor, vendor_b = uuid4(), uuid4(), uuid4()
    previous_primary_id, historical_contact_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for user_id, email in (
            (admin_id, "contact-create-admin@example.test"),
            (reader_id, "contact-create-reader@example.test"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Contact', 'Creator', 'contact', 'creator'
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
                    "name": f"Contact create org {index}",
                    "domain": f"contact-create-{index}.example.test",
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
        for vendor_id, organization_id, name, archived_at in (
            (vendor_a, organization_a, "Contact Create Vendor", None),
            (
                archived_vendor,
                organization_a,
                "Archived Contact Vendor",
                datetime.now(UTC),
            ),
            (vendor_b, organization_b, "Other Tenant Vendor", None),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name, archived_at
                    ) VALUES (:id, :organization_id, :name, :normalized_name, :archived_at)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": name.casefold(),
                    "archived_at": archived_at,
                },
            )
        await connection.execute(
            text("""
                INSERT INTO vendor_contacts (
                    id, organization_id, vendor_id, first_name, last_name,
                    email, is_primary
                ) VALUES (
                    :id, :organization_id, :vendor_id, 'Old', 'Primary',
                    'old-primary@example.test', true
                )
                """),
            {
                "id": previous_primary_id,
                "organization_id": organization_a,
                "vendor_id": vendor_a,
            },
        )
        await connection.execute(
            text("""
                INSERT INTO vendor_contacts (
                    id, organization_id, vendor_id, first_name, last_name,
                    email, deactivated_at
                ) VALUES (
                    :id, :organization_id, :vendor_id, 'Returning', 'Person',
                    'returning@example.test', now()
                )
                """),
            {
                "id": historical_contact_id,
                "organization_id": organization_a,
                "vendor_id": vendor_a,
            },
        )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_id, 0)}",
        "Idempotency-Key": "vendor-contact-create-primary",
    }
    payload = {
        "first_name": "  New  ",
        "last_name": "  Primary  ",
        "email": "new-primary@example.com",
        "is_primary": True,
    }
    created = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json=payload,
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["first_name"] == "New"
    assert created_body["last_name"] == "Primary"
    assert created_body["is_primary"] is True

    replay = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json=payload,
        headers=admin_headers,
    )
    assert replay.status_code == 201
    assert replay.json() == created_body

    mismatch = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json={**payload, "last_name": "Different"},
        headers=admin_headers,
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["type"] == "urn:clearproof:problem:idempotency-key-conflict"

    readded = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json={
            "first_name": "Returning",
            "last_name": "Person",
            "email": "returning@example.com",
        },
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-readd"},
    )
    assert readded.status_code == 201
    assert readded.json()["id"] != str(historical_contact_id)

    unreachable = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json={"first_name": "No", "last_name": "Reachability"},
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-no-reachability"},
    )
    assert unreachable.status_code == 422

    archived_response = await client.post(
        f"/api/v1/vendors/{archived_vendor}/contacts",
        json={"first_name": "Archived", "last_name": "Vendor", "phone": "555-0101"},
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-archived"},
    )
    assert archived_response.status_code == 409

    cross_tenant_response = await client.post(
        f"/api/v1/vendors/{vendor_b}/contacts",
        json={"first_name": "Cross", "last_name": "Tenant", "phone": "555-0102"},
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-cross-tenant"},
    )
    assert cross_tenant_response.status_code == 404

    read_only_response = await client.post(
        f"/api/v1/vendors/{vendor_a}/contacts",
        json={"first_name": "Forbidden", "last_name": "User", "phone": "555-0103"},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_id, 0)}",
            "Idempotency-Key": "vendor-contact-read-only",
        },
    )
    assert read_only_response.status_code == 403

    async with migration_engine.connect() as connection:
        primary_contacts = await connection.execute(
            text("""
                SELECT id, is_primary FROM vendor_contacts
                WHERE organization_id = :organization_id AND vendor_id = :vendor_id
                AND deactivated_at IS NULL
                """),
            {"organization_id": organization_a, "vendor_id": vendor_a},
        )
        primary_state = {contact_id: is_primary for contact_id, is_primary in primary_contacts}
        assert primary_state[previous_primary_id] is False
        assert primary_state[UUID(created_body["id"])] is True
        assert primary_state[UUID(readded.json()["id"])] is False
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id
                AND action = 'vendor.contact.created'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id
                AND action = 'vendor_contacts.create'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )


async def test_vendor_contact_patch_updates_fields_and_primary_atomically(
    vendor_contact_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_contact_client
    admin_id, reader_id = uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    vendor_a, archived_vendor, vendor_b = uuid4(), uuid4(), uuid4()
    primary_id, target_id, deactivated_id, other_tenant_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    async with migration_engine.begin() as connection:
        for user_id, email in (
            (admin_id, "contact-update-admin@example.test"),
            (reader_id, "contact-update-reader@example.test"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Contact', 'Updater', 'contact', 'updater'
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
                    "name": f"Contact update org {index}",
                    "domain": f"contact-update-{index}.example.test",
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
        for vendor_id, organization_id, name, archived_at in (
            (vendor_a, organization_a, "Contact update vendor", None),
            (
                archived_vendor,
                organization_a,
                "Archived contact vendor",
                datetime.now(UTC),
            ),
            (vendor_b, organization_b, "Other tenant vendor", None),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name, archived_at
                    ) VALUES (:id, :organization_id, :name, :normalized_name, :archived_at)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": name.casefold(),
                    "archived_at": archived_at,
                },
            )
        contact_rows = (
            (
                primary_id,
                organization_a,
                vendor_a,
                "Old",
                "Primary",
                "old@example.test",
                None,
                True,
            ),
            (
                target_id,
                organization_a,
                vendor_a,
                "Target",
                "Contact",
                "target@example.test",
                "555-0101",
                False,
            ),
            (
                deactivated_id,
                organization_a,
                vendor_a,
                "Historical",
                "Contact",
                "historical@example.test",
                None,
                False,
            ),
            (
                other_tenant_id,
                organization_b,
                vendor_b,
                "Other",
                "Tenant",
                "other@example.test",
                None,
                False,
            ),
        )
        for (
            contact_id,
            organization_id,
            vendor_id,
            first_name,
            last_name,
            email,
            phone,
            is_primary,
        ) in contact_rows:
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        id, organization_id, vendor_id, first_name, last_name,
                        email, phone, is_primary, deactivated_at
                    ) VALUES (
                        :id, :organization_id, :vendor_id, :first_name, :last_name,
                        :email, :phone, :is_primary, :deactivated_at
                    )
                    """),
                {
                    "id": contact_id,
                    "organization_id": organization_id,
                    "vendor_id": vendor_id,
                    "first_name": first_name,
                    "last_name": last_name,
                    "email": email,
                    "phone": phone,
                    "is_primary": is_primary,
                    "deactivated_at": (datetime.now(UTC) if contact_id == deactivated_id else None),
                },
            )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_id, 0)}",
        "Idempotency-Key": "vendor-contact-update-1",
    }
    payload = {
        "first_name": "  Updated  ",
        "email": None,
        "phone": "  555-0199  ",
        "job_title": "  Manager  ",
        "is_primary": True,
    }
    updated = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{target_id}",
        json=payload,
        headers=admin_headers,
    )
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["first_name"] == "Updated"
    assert updated_body["last_name"] == "Contact"
    assert updated_body["email"] is None
    assert updated_body["phone"] == "555-0199"
    assert updated_body["job_title"] == "Manager"
    assert updated_body["is_primary"] is True

    replay = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{target_id}",
        json=payload,
        headers=admin_headers,
    )
    assert replay.status_code == 200
    assert replay.json() == updated_body

    mismatch = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{target_id}",
        json={**payload, "job_title": "Different"},
        headers=admin_headers,
    )
    assert mismatch.status_code == 409

    unreachable = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{target_id}",
        json={"email": None, "phone": None},
        headers={
            **admin_headers,
            "Idempotency-Key": "vendor-contact-update-unreachable",
        },
    )
    assert unreachable.status_code == 422

    deactivated = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{deactivated_id}",
        json={"job_title": "Cannot update history"},
        headers={
            **admin_headers,
            "Idempotency-Key": "vendor-contact-update-deactivated",
        },
    )
    assert deactivated.status_code == 409

    archived = await client.patch(
        f"/api/v1/vendors/{archived_vendor}/contacts/{uuid4()}",
        json={"phone": "555-0198"},
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-update-archived"},
    )
    assert archived.status_code == 409

    cross_tenant = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{other_tenant_id}",
        json={"job_title": "Cross tenant"},
        headers={
            **admin_headers,
            "Idempotency-Key": "vendor-contact-update-cross-tenant",
        },
    )
    assert cross_tenant.status_code == 404

    read_only = await client.patch(
        f"/api/v1/vendors/{vendor_a}/contacts/{target_id}",
        json={"job_title": "Forbidden"},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_id, 0)}",
            "Idempotency-Key": "vendor-contact-update-read-only",
        },
    )
    assert read_only.status_code == 403

    async with migration_engine.connect() as connection:
        primary_state = await connection.execute(
            text("""
                SELECT id, is_primary FROM vendor_contacts
                WHERE organization_id = :organization_id AND vendor_id = :vendor_id
                AND deactivated_at IS NULL
                """),
            {"organization_id": organization_a, "vendor_id": vendor_a},
        )
        assert {contact_id: is_primary for contact_id, is_primary in primary_state} == {
            primary_id: False,
            target_id: True,
        }
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id
                AND action = 'vendor.contact.updated'
                """),
                {"organization_id": organization_a},
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id
                AND action = 'vendor_contacts.update'
                """),
                {"organization_id": organization_a},
            )
            == 1
        )


async def test_vendor_contact_delete_soft_deactivates_and_is_idempotent(
    vendor_contact_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = vendor_contact_client
    admin_id, reader_id = uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    vendor_a, archived_vendor, vendor_b = uuid4(), uuid4(), uuid4()
    primary_contact_id, secondary_contact_id, archived_contact_id, other_contact_id = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    async with migration_engine.begin() as connection:
        for user_id, email in (
            (admin_id, "contact-delete-admin@example.test"),
            (reader_id, "contact-delete-reader@example.test"),
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Contact', 'Deleter', 'contact', 'deleter'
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
                    "name": f"Contact delete org {index}",
                    "domain": f"contact-delete-{index}.example.test",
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
        for vendor_id, organization_id, name, archive_time in (
            (vendor_a, organization_a, "Contact delete vendor", None),
            (
                archived_vendor,
                organization_a,
                "Archived contact vendor",
                datetime.now(UTC),
            ),
            (vendor_b, organization_b, "Other tenant vendor", None),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name, archived_at
                    ) VALUES (:id, :organization_id, :name, :normalized_name, :archived_at)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": name,
                    "normalized_name": name.casefold(),
                    "archived_at": archive_time,
                },
            )
        for contact_id, organization_id, vendor_id, first_name, is_primary in (
            (primary_contact_id, organization_a, vendor_a, "Primary", True),
            (secondary_contact_id, organization_a, vendor_a, "Secondary", False),
            (archived_contact_id, organization_a, archived_vendor, "Archived", False),
            (other_contact_id, organization_b, vendor_b, "Other tenant", False),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        id, organization_id, vendor_id, first_name, last_name,
                        email, is_primary
                    ) VALUES (
                        :id, :organization_id, :vendor_id, :first_name, 'Contact',
                        :email, :is_primary
                    )
                    """),
                {
                    "id": contact_id,
                    "organization_id": organization_id,
                    "vendor_id": vendor_id,
                    "first_name": first_name,
                    "email": f"{first_name.casefold().replace(' ', '-')}@example.test",
                    "is_primary": is_primary,
                },
            )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_id, 0)}",
        "Idempotency-Key": "vendor-contact-delete-primary",
    }
    delete_path = f"/api/v1/vendors/{vendor_a}/contacts/{primary_contact_id}"
    deleted = await client.delete(delete_path, headers=admin_headers)
    assert deleted.status_code == 204
    assert deleted.content == b""

    replay = await client.delete(delete_path, headers=admin_headers)
    assert replay.status_code == 204
    assert replay.content == b""

    repeated_delete = await client.delete(
        delete_path,
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-delete-repeat"},
    )
    assert repeated_delete.status_code == 204

    cross_tenant_contact = await client.delete(
        f"/api/v1/vendors/{vendor_a}/contacts/{other_contact_id}",
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-delete-cross"},
    )
    assert cross_tenant_contact.status_code == 404

    archived_contact = await client.delete(
        f"/api/v1/vendors/{archived_vendor}/contacts/{archived_contact_id}",
        headers={**admin_headers, "Idempotency-Key": "vendor-contact-delete-archived"},
    )
    assert archived_contact.status_code == 409

    read_only_delete = await client.delete(
        f"/api/v1/vendors/{vendor_a}/contacts/{secondary_contact_id}",
        headers={
            "Authorization": f"Bearer {create_access_token(reader_id, 0)}",
            "Idempotency-Key": "vendor-contact-delete-read-only",
        },
    )
    assert read_only_delete.status_code == 403

    async with migration_engine.connect() as connection:
        retained = await connection.execute(
            text("""
                SELECT deactivated_at, is_primary FROM vendor_contacts WHERE id = :id
                """),
            {"id": primary_contact_id},
        )
        deactivated_at, retained_primary_flag = retained.one()
        assert deactivated_at is not None
        assert retained_primary_flag
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM vendor_contacts
                WHERE organization_id = :organization_id AND vendor_id = :vendor_id
                AND is_primary AND deactivated_at IS NULL
                """),
                {"organization_id": organization_a, "vendor_id": vendor_a},
            )
            == 0
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM vendor_contacts WHERE id = :id"),
                {"id": primary_contact_id},
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE organization_id = :organization_id
                AND action = 'vendor.contact.deactivated'
                """),
                {"organization_id": organization_a},
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id
                AND action = 'vendor_contacts.deactivate'
                """),
                {"organization_id": organization_a},
            )
            == 2
        )
