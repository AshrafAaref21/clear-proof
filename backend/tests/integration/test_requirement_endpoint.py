from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.tokens import create_access_token
from app.main import create_app

_JWT_KEY = "requirement-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def requirement_client(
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


async def test_requirement_list_returns_current_revisions_and_scopes_tenant(
    requirement_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = requirement_client
    user_ids = (uuid4(), uuid4(), uuid4())
    organization_ids = (uuid4(), uuid4())
    requirement_ids = (uuid4(), uuid4(), uuid4())
    revision_ids = (uuid4(), uuid4(), uuid4())

    async with migration_engine.begin() as connection:
        for index, user_id in enumerate(user_ids):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Requirement', 'Reader',
                        'requirement', 'reader'
                    )
                    """),
                {"id": user_id, "email": f"requirement-reader{index}@example.test"},
            )
        for index, organization_id in enumerate(organization_ids):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Requirement endpoint org {index}",
                    "domain": f"requirement-endpoint-{index}.example.test",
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
                "organization_id": organization_ids[0],
                "reader_id": user_ids[0],
                "inactive_id": user_ids[1],
                "other_organization_id": organization_ids[1],
                "other_reader_id": user_ids[2],
            },
        )

        requirements = (
            (requirement_ids[0], organization_ids[0], "beta", True),
            (requirement_ids[1], organization_ids[0], "alpha", False),
            (requirement_ids[2], organization_ids[1], "aardvark", True),
        )
        for requirement_id, organization_id, normalized_name, is_active in requirements:
            await connection.execute(
                text("""
                    INSERT INTO requirements (
                        id, organization_id, normalized_name,
                        current_revision_number, is_active
                    ) VALUES (:id, :organization_id, :normalized_name, 1, :is_active)
                    """),
                {
                    "id": requirement_id,
                    "organization_id": organization_id,
                    "normalized_name": normalized_name,
                    "is_active": is_active,
                },
            )

        revision_data = (
            (
                revision_ids[0],
                organization_ids[0],
                requirement_ids[0],
                "Beta",
                "beta desc",
                "contract",
            ),
            (
                revision_ids[1],
                organization_ids[0],
                requirement_ids[1],
                "Alpha",
                "alpha desc",
                "tax_form",
            ),
            (
                revision_ids[2],
                organization_ids[1],
                requirement_ids[2],
                "Aardvark",
                "other org desc",
                "other",
            ),
        )
        for (
            revision_id,
            organization_id,
            requirement_id,
            name,
            description,
            document_type,
        ) in revision_data:
            await connection.execute(
                text("""
                    INSERT INTO requirement_revisions (
                        id, organization_id, requirement_id, revision_number,
                        name, description, document_type
                    ) VALUES (
                        :id, :organization_id, :requirement_id, 1,
                        :name, :description, :document_type
                    )
                    """),
                {
                    "id": revision_id,
                    "organization_id": organization_id,
                    "requirement_id": requirement_id,
                    "name": name,
                    "description": description,
                    "document_type": document_type,
                },
            )

    reader_headers = {"Authorization": f"Bearer {create_access_token(user_ids[0], 0)}"}
    first_page = await client.get(
        "/api/v1/requirements",
        params={"limit": 1},
        headers=reader_headers,
    )
    assert first_page.status_code == 200
    first_body = first_page.json()
    assert len(first_body["items"]) == 1
    assert first_body["items"][0]["current_revision"]["name"] == "Alpha"
    assert first_body["items"][0]["is_active"] is False
    assert first_body["items"][0]["current_revision"]["name"] == "Alpha"
    assert first_body["items"][0]["current_revision"]["document_type"] == "tax_form"
    assert first_body["next_cursor"] is not None

    second_page = await client.get(
        "/api/v1/requirements",
        params={"limit": 1, "cursor": first_body["next_cursor"]},
        headers=reader_headers,
    )
    assert second_page.status_code == 200
    assert second_page.json()["items"][0]["current_revision"]["name"] == "Beta"
    assert second_page.json()["next_cursor"] is None

    other_org_headers = {"Authorization": f"Bearer {create_access_token(user_ids[2], 0)}"}
    other_org_page = await client.get(
        "/api/v1/requirements",
        headers=other_org_headers,
    )
    assert other_org_page.status_code == 200
    assert [item["current_revision"]["name"] for item in other_org_page.json()["items"]] == [
        "Aardvark"
    ]

    cross_tenant_cursor = await client.get(
        "/api/v1/requirements",
        params={"cursor": first_body["next_cursor"]},
        headers=other_org_headers,
    )
    assert cross_tenant_cursor.status_code == 400
    assert cross_tenant_cursor.json()["type"] == "urn:clearproof:problem:invalid-cursor"

    invalid_cursor = await client.get(
        "/api/v1/requirements?cursor=invalid",
        headers=reader_headers,
    )
    assert invalid_cursor.status_code == 400

    inactive_headers = {"Authorization": f"Bearer {create_access_token(user_ids[1], 0)}"}
    forbidden = await client.get("/api/v1/requirements", headers=inactive_headers)
    assert forbidden.status_code == 403


async def test_requirement_create_persists_revision_audit_and_idempotency(
    requirement_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = requirement_client
    admin_a, reader_a, admin_b = uuid4(), uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate((admin_a, reader_a, admin_b)):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Requirement', 'Creator',
                        'requirement', 'creator'
                    )
                    """),
                {"id": user_id, "email": f"requirement-create{index}@example.test"},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Requirement create org {index}",
                    "domain": f"requirement-create-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :reader_id, 'read_only'),
                       (:other_organization_id, :other_admin_id, 'admin')
                """),
            {
                "organization_id": organization_a,
                "admin_id": admin_a,
                "reader_id": reader_a,
                "other_organization_id": organization_b,
                "other_admin_id": admin_b,
            },
        )

    admin_headers = {
        "Authorization": f"Bearer {create_access_token(admin_a, 0)}",
        "Idempotency-Key": "requirement-create-1",
    }
    payload = {
        "name": "  Insurance Requirements  ",
        "description": "  Provide current insurance evidence  ",
        "document_type": "certificate_of_insurance",
        "is_active": False,
    }
    created = await client.post("/api/v1/requirements", json=payload, headers=admin_headers)
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["organization_id"] == str(organization_a)
    assert created_body["is_active"] is False
    assert created_body["current_revision_number"] == 1
    assert created_body["current_revision"]["revision_number"] == 1
    assert created_body["current_revision"]["name"] == "Insurance Requirements"
    assert created_body["current_revision"]["description"] == "Provide current insurance evidence"
    assert created_body["current_revision"]["document_type"] == "certificate_of_insurance"

    replay = await client.post("/api/v1/requirements", json=payload, headers=admin_headers)
    assert replay.status_code == 201
    assert replay.json() == created_body

    mismatch = await client.post(
        "/api/v1/requirements",
        json={**payload, "description": "Different conditions"},
        headers=admin_headers,
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["type"] == "urn:clearproof:problem:idempotency-key-conflict"

    duplicate_name = await client.post(
        "/api/v1/requirements",
        json={**payload, "name": "insurance requirements"},
        headers={**admin_headers, "Idempotency-Key": "requirement-create-duplicate"},
    )
    assert duplicate_name.status_code == 409
    assert duplicate_name.json()["type"] == "urn:clearproof:problem:duplicate-requirement"

    reader_response = await client.post(
        "/api/v1/requirements",
        json=payload,
        headers={
            "Authorization": f"Bearer {create_access_token(reader_a, 0)}",
            "Idempotency-Key": "requirement-create-read-only",
        },
    )
    assert reader_response.status_code == 403

    tenant_override = await client.post(
        "/api/v1/requirements",
        json={**payload, "organization_id": str(organization_b)},
        headers={
            **admin_headers,
            "Idempotency-Key": "requirement-create-tenant-override",
        },
    )
    assert tenant_override.status_code == 422

    other_org_create = await client.post(
        "/api/v1/requirements",
        json={
            "name": "insurance requirements",
            "description": "Other tenant",
            "document_type": "other",
        },
        headers={
            "Authorization": f"Bearer {create_access_token(admin_b, 0)}",
            "Idempotency-Key": "requirement-create-other-org",
        },
    )
    assert other_org_create.status_code == 201
    assert other_org_create.json()["organization_id"] == str(organization_b)

    async with migration_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM requirements")) == 2
        assert await connection.scalar(text("SELECT count(*) FROM requirement_revisions")) == 2
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events WHERE action = 'requirement.created'
                """)
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE action = 'requirements.create'
                """)
            )
            == 2
        )


async def test_requirement_patch_revises_and_updates_lifecycle_idempotently(
    requirement_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = requirement_client
    admin_a, reader_a, admin_b = uuid4(), uuid4(), uuid4()
    organization_a, organization_b = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate((admin_a, reader_a, admin_b)):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Requirement', 'Editor',
                        'requirement', 'editor'
                    )
                    """),
                {"id": user_id, "email": f"requirement-edit{index}@example.test"},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Requirement edit org {index}",
                    "domain": f"requirement-edit-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :reader_id, 'read_only'),
                       (:other_organization_id, :other_admin_id, 'admin')
                """),
            {
                "organization_id": organization_a,
                "admin_id": admin_a,
                "reader_id": reader_a,
                "other_organization_id": organization_b,
                "other_admin_id": admin_b,
            },
        )

    admin_headers = {"Authorization": f"Bearer {create_access_token(admin_a, 0)}"}
    created = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Insurance",
            "description": "Current insurance evidence",
            "document_type": "certificate_of_insurance",
        },
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-create-1"},
    )
    assert created.status_code == 201, created.text
    requirement_id = created.json()["id"]

    update_headers = {
        **admin_headers,
        "Idempotency-Key": "requirement-edit-revision-1",
    }
    update_payload = {
        "name": "  Insurance Evidence  ",
        "description": "  Updated evidence rules  ",
        "document_type": "tax_form",
    }
    updated = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json=update_payload,
        headers=update_headers,
    )
    assert updated.status_code == 200, updated.text
    updated_body = updated.json()
    assert updated_body["current_revision_number"] == 2
    assert updated_body["current_revision"]["revision_number"] == 2
    assert updated_body["current_revision"]["name"] == "Insurance Evidence"
    assert updated_body["current_revision"]["description"] == "Updated evidence rules"
    assert updated_body["current_revision"]["document_type"] == "tax_form"

    replay = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json=update_payload,
        headers=update_headers,
    )
    assert replay.status_code == 200
    assert replay.json() == updated_body

    mismatched_replay = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"description": "A different change"},
        headers=update_headers,
    )
    assert mismatched_replay.status_code == 409

    noop = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"name": "Insurance Evidence"},
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-noop"},
    )
    assert noop.status_code == 200
    assert noop.json() == updated_body

    deactivated = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"is_active": False},
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-deactivate"},
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["is_active"] is False
    assert deactivated.json()["current_revision_number"] == 2

    activated = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"is_active": True},
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-activate"},
    )
    assert activated.status_code == 200
    assert activated.json()["is_active"] is True
    assert activated.json()["current_revision_number"] == 2

    second_requirement = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Other Requirement",
            "description": "Other evidence",
            "document_type": "other",
        },
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-create-2"},
    )
    assert second_requirement.status_code == 201
    duplicate_name = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"name": " other requirement "},
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-duplicate"},
    )
    assert duplicate_name.status_code == 409

    reader_response = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"description": "Unauthorized change"},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_a, 0)}",
            "Idempotency-Key": "requirement-edit-read-only",
        },
    )
    assert reader_response.status_code == 403

    other_org_response = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={"description": "Cross-tenant change"},
        headers={
            "Authorization": f"Bearer {create_access_token(admin_b, 0)}",
            "Idempotency-Key": "requirement-edit-cross-tenant",
        },
    )
    assert other_org_response.status_code == 404

    empty_patch = await client.patch(
        f"/api/v1/requirements/{requirement_id}",
        json={},
        headers={**admin_headers, "Idempotency-Key": "requirement-edit-empty"},
    )
    assert empty_patch.status_code == 422

    async with migration_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM requirement_revisions")) == 3
        original_revision = await connection.execute(
            text("""
                SELECT name, description, document_type
                FROM requirement_revisions
                WHERE requirement_id = :requirement_id AND revision_number = 1
                """),
            {"requirement_id": requirement_id},
        )
        assert original_revision.one() == (
            "Insurance",
            "Current insurance evidence",
            "certificate_of_insurance",
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'requirement.revised'")
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'requirement.deactivated'")
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'requirement.activated'")
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys WHERE action = 'requirements.update'
                """)
            )
            == 4
        )
