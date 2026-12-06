from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.tokens import create_access_token
from app.main import create_app

_JWT_KEY = "assignment-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def assignment_client(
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


async def test_bulk_assignment_is_atomic_idempotent_and_revision_pinned(
    assignment_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = assignment_client
    admin_a, officer_a, reader_a, admin_b = (uuid4() for _ in range(4))
    organization_a, organization_b = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate((admin_a, officer_a, reader_a, admin_b)):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Assignment', 'Tester',
                        'assignment', 'tester'
                    )
                    """),
                {"id": user_id, "email": f"assignment-test{index}@example.test"},
            )
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("""
                    INSERT INTO organizations (id, name, domain)
                    VALUES (:id, :name, :domain)
                    """),
                {
                    "id": organization_id,
                    "name": f"Assignment test org {index}",
                    "domain": f"assignment-test-{index}.example.test",
                },
            )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :officer_id, 'compliance_officer'),
                       (:organization_id, :reader_id, 'read_only'),
                       (:other_organization_id, :other_admin_id, 'admin')
                """),
            {
                "organization_id": organization_a,
                "admin_id": admin_a,
                "officer_id": officer_a,
                "reader_id": reader_a,
                "other_organization_id": organization_b,
                "other_admin_id": admin_b,
            },
        )

    admin_headers = {"Authorization": f"Bearer {create_access_token(admin_a, 0)}"}
    officer_headers = {"Authorization": f"Bearer {create_access_token(officer_a, 0)}"}
    vendor_response = await client.post(
        "/api/v1/vendors",
        json={"name": "Assignment Vendor"},
        headers={**admin_headers, "Idempotency-Key": "assignment-vendor-create"},
    )
    assert vendor_response.status_code == 201, vendor_response.text
    vendor_id = vendor_response.json()["id"]

    requirement_one_response = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Insurance Evidence",
            "description": "Current insurance evidence",
            "document_type": "certificate_of_insurance",
        },
        headers={**admin_headers, "Idempotency-Key": "assignment-requirement-1"},
    )
    requirement_two_response = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Tax Evidence",
            "description": "Current tax evidence",
            "document_type": "tax_form",
        },
        headers={**admin_headers, "Idempotency-Key": "assignment-requirement-2"},
    )
    inactive_requirement_response = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Inactive Evidence",
            "description": "Inactive evidence",
            "document_type": "other",
            "is_active": False,
        },
        headers={**admin_headers, "Idempotency-Key": "assignment-requirement-3"},
    )
    other_org_requirement_response = await client.post(
        "/api/v1/requirements",
        json={
            "name": "Other Tenant Evidence",
            "description": "Other tenant evidence",
            "document_type": "other",
        },
        headers={
            "Authorization": f"Bearer {create_access_token(admin_b, 0)}",
            "Idempotency-Key": "assignment-requirement-other-org",
        },
    )
    assert requirement_one_response.status_code == 201
    assert requirement_two_response.status_code == 201
    assert inactive_requirement_response.status_code == 201
    assert other_org_requirement_response.status_code == 201
    requirement_one_id = requirement_one_response.json()["id"]
    requirement_two_id = requirement_two_response.json()["id"]
    inactive_requirement_id = inactive_requirement_response.json()["id"]
    other_org_requirement_id = other_org_requirement_response.json()["id"]

    revised_requirement = await client.patch(
        f"/api/v1/requirements/{requirement_one_id}",
        json={"description": "Revised insurance evidence"},
        headers={**admin_headers, "Idempotency-Key": "assignment-revision-before"},
    )
    assert revised_requirement.status_code == 200
    assert revised_requirement.json()["current_revision_number"] == 2

    assignment_headers = {
        **officer_headers,
        "Idempotency-Key": "assignment-bulk-create",
    }
    assignment_payload = {"requirement_ids": [requirement_one_id, requirement_two_id]}
    assigned = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json=assignment_payload,
        headers=assignment_headers,
    )
    assert assigned.status_code == 200, assigned.text
    assigned_body = assigned.json()
    assert len(assigned_body["items"]) == 2
    by_requirement = {item["requirement_id"]: item for item in assigned_body["items"]}
    assert by_requirement[requirement_one_id]["requirement_revision"]["revision_number"] == 2
    assert by_requirement[requirement_two_id]["requirement_revision"]["revision_number"] == 1

    replay = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json=assignment_payload,
        headers=assignment_headers,
    )
    assert replay.status_code == 200
    assert replay.json() == assigned_body

    key_mismatch = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_one_id]},
        headers=assignment_headers,
    )
    assert key_mismatch.status_code == 409

    repeated_assignment = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json=assignment_payload,
        headers={**officer_headers, "Idempotency-Key": "assignment-repeat"},
    )
    assert repeated_assignment.status_code == 200
    assert repeated_assignment.json() == assigned_body

    revised_again = await client.patch(
        f"/api/v1/requirements/{requirement_one_id}",
        json={"description": "A later requirement revision"},
        headers={**admin_headers, "Idempotency-Key": "assignment-revision-after"},
    )
    assert revised_again.status_code == 200
    assert revised_again.json()["current_revision_number"] == 3
    pinned_assignment = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_one_id]},
        headers={
            **officer_headers,
            "Idempotency-Key": "assignment-repeat-after-revision",
        },
    )
    assert pinned_assignment.status_code == 200
    pinned_item = next(
        item
        for item in pinned_assignment.json()["items"]
        if item["requirement_id"] == requirement_one_id
    )
    assert pinned_item["requirement_revision"]["revision_number"] == 2

    inactive_requirement_revision = await client.patch(
        f"/api/v1/requirements/{requirement_two_id}",
        json={"description": "Updated tax evidence", "is_active": False},
        headers={**admin_headers, "Idempotency-Key": "assignment-inactive-revision"},
    )
    assert inactive_requirement_revision.status_code == 200
    assert inactive_requirement_revision.json()["current_revision_number"] == 2

    assignment_one_id = by_requirement[requirement_one_id]["id"]
    assignment_two_id = by_requirement[requirement_two_id]["id"]
    apply_one_url = f"/api/v1/vendors/{vendor_id}/assignments/{assignment_one_id}/apply-latest"
    apply_one_headers = {
        **admin_headers,
        "Idempotency-Key": "assignment-apply-latest-1",
    }
    applied = await client.post(apply_one_url, headers=apply_one_headers)
    assert applied.status_code == 200, applied.text
    applied_body = applied.json()
    assert applied_body["id"] == assignment_one_id
    assert applied_body["requirement_revision"]["revision_number"] == 3

    applied_replay = await client.post(apply_one_url, headers=apply_one_headers)
    assert applied_replay.status_code == 200
    assert applied_replay.json() == applied_body

    already_latest = await client.post(
        apply_one_url,
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-noop-1"},
    )
    assert already_latest.status_code == 200
    assert already_latest.json() == applied_body

    apply_key_mismatch = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments/{assignment_two_id}/apply-latest",
        headers=apply_one_headers,
    )
    assert apply_key_mismatch.status_code == 409

    officer_apply = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments/{assignment_two_id}/apply-latest",
        headers={
            **officer_headers,
            "Idempotency-Key": "assignment-apply-officer",
        },
    )
    assert officer_apply.status_code == 403

    apply_two_url = f"/api/v1/vendors/{vendor_id}/assignments/{assignment_two_id}/apply-latest"
    applied_inactive_requirement = await client.post(
        apply_two_url,
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-latest-2"},
    )
    assert applied_inactive_requirement.status_code == 200
    assert applied_inactive_requirement.json()["requirement_revision"]["revision_number"] == 2

    already_latest_inactive = await client.post(
        apply_two_url,
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-noop-2"},
    )
    assert already_latest_inactive.status_code == 200
    assert already_latest_inactive.json() == applied_inactive_requirement.json()

    missing_apply = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments/{uuid4()}/apply-latest",
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-missing"},
    )
    assert missing_apply.status_code == 404

    duplicate_ids = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_two_id, requirement_two_id]},
        headers={**officer_headers, "Idempotency-Key": "assignment-duplicate-ids"},
    )
    assert duplicate_ids.status_code == 422

    inactive_requirement = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_two_id, inactive_requirement_id]},
        headers={**officer_headers, "Idempotency-Key": "assignment-inactive"},
    )
    assert inactive_requirement.status_code == 409

    cross_tenant_requirement = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_two_id, other_org_requirement_id]},
        headers={**officer_headers, "Idempotency-Key": "assignment-cross-tenant"},
    )
    assert cross_tenant_requirement.status_code == 404

    missing_requirement = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [str(uuid4())]},
        headers={**officer_headers, "Idempotency-Key": "assignment-missing"},
    )
    assert missing_requirement.status_code == 404

    read_only_response = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [requirement_two_id]},
        headers={
            "Authorization": f"Bearer {create_access_token(reader_a, 0)}",
            "Idempotency-Key": "assignment-read-only",
        },
    )
    assert read_only_response.status_code == 403

    cross_tenant_vendor = await client.post(
        f"/api/v1/vendors/{vendor_id}/assignments",
        json={"requirement_ids": [other_org_requirement_id]},
        headers={
            "Authorization": f"Bearer {create_access_token(admin_b, 0)}",
            "Idempotency-Key": "assignment-vendor-cross-tenant",
        },
    )
    assert cross_tenant_vendor.status_code == 404

    archived_vendor_response = await client.post(
        "/api/v1/vendors",
        json={"name": "Archived Assignment Vendor"},
        headers={
            **admin_headers,
            "Idempotency-Key": "assignment-vendor-archived-create",
        },
    )
    assert archived_vendor_response.status_code == 201
    archived_vendor_id = archived_vendor_response.json()["id"]
    archived = await client.post(
        f"/api/v1/vendors/{archived_vendor_id}/archive",
        headers={**admin_headers, "Idempotency-Key": "assignment-vendor-archive"},
    )
    assert archived.status_code == 200
    archived_assignment = await client.post(
        f"/api/v1/vendors/{archived_vendor_id}/assignments",
        json={"requirement_ids": [requirement_two_id]},
        headers={**officer_headers, "Idempotency-Key": "assignment-vendor-archived"},
    )
    assert archived_assignment.status_code == 409

    assignment_id = assignment_one_id
    unassign_url = f"/api/v1/vendors/{vendor_id}/assignments/{assignment_id}"
    unassign_headers = {
        **officer_headers,
        "Idempotency-Key": "assignment-unassign-1",
    }
    unassigned = await client.delete(unassign_url, headers=unassign_headers)
    assert unassigned.status_code == 204
    async with migration_engine.connect() as connection:
        first_deactivated_at = await connection.scalar(
            text("""
                SELECT deactivated_at FROM vendor_requirement_assignments
                WHERE id = :assignment_id
                """),
            {"assignment_id": UUID(assignment_id)},
        )
    assert first_deactivated_at is not None
    inactive_assignment_apply = await client.post(
        apply_one_url,
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-inactive"},
    )
    assert inactive_assignment_apply.status_code == 409

    archived_original_vendor = await client.post(
        f"/api/v1/vendors/{vendor_id}/archive",
        headers={**admin_headers, "Idempotency-Key": "assignment-archive-original"},
    )
    assert archived_original_vendor.status_code == 200
    archived_apply = await client.post(
        apply_two_url,
        headers={**admin_headers, "Idempotency-Key": "assignment-apply-archived"},
    )
    assert archived_apply.status_code == 409

    replayed_unassign = await client.delete(unassign_url, headers=unassign_headers)
    assert replayed_unassign.status_code == 204
    assert replayed_unassign.content == b""

    repeated_unassign = await client.delete(
        unassign_url,
        headers={**officer_headers, "Idempotency-Key": "assignment-unassign-repeat"},
    )
    assert repeated_unassign.status_code == 204
    assert repeated_unassign.content == b""
    async with migration_engine.connect() as connection:
        repeated_deactivated_at = await connection.scalar(
            text("""
                SELECT deactivated_at FROM vendor_requirement_assignments
                WHERE id = :assignment_id
                """),
            {"assignment_id": UUID(assignment_id)},
        )
    assert repeated_deactivated_at == first_deactivated_at

    idempotency_conflict = await client.delete(
        f"/api/v1/vendors/{vendor_id}/assignments/{by_requirement[requirement_two_id]['id']}",
        headers=unassign_headers,
    )
    assert idempotency_conflict.status_code == 409

    read_only_unassign = await client.delete(
        f"/api/v1/vendors/{vendor_id}/assignments/{by_requirement[requirement_two_id]['id']}",
        headers={
            "Authorization": f"Bearer {create_access_token(reader_a, 0)}",
            "Idempotency-Key": "assignment-unassign-read-only",
        },
    )
    assert read_only_unassign.status_code == 403

    cross_tenant_unassign = await client.delete(
        unassign_url,
        headers={
            "Authorization": f"Bearer {create_access_token(admin_b, 0)}",
            "Idempotency-Key": "assignment-unassign-cross-tenant",
        },
    )
    assert cross_tenant_unassign.status_code == 404

    missing_unassign = await client.delete(
        f"/api/v1/vendors/{vendor_id}/assignments/{uuid4()}",
        headers={**officer_headers, "Idempotency-Key": "assignment-unassign-missing"},
    )
    assert missing_unassign.status_code == 404

    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(text("SELECT count(*) FROM vendor_requirement_assignments"))
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE action = 'vendor.requirement.assigned'
                """)
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE action = 'assignments.create'
                """)
            )
            == 3
        )
        deactivated_assignment = await connection.execute(
            text("""
                SELECT deactivated_at, deactivated_by_user_id, requirement_revision_id
                FROM vendor_requirement_assignments
                WHERE id = :assignment_id
                """),
            {"assignment_id": UUID(assignment_id)},
        )
        deactivated_at, deactivated_by, revision_id = deactivated_assignment.one()
        assert deactivated_at is not None
        assert deactivated_by == officer_a
        assert str(revision_id) == applied_body["requirement_revision_id"]
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE action = 'vendor.requirement.unassigned'
                """)
            )
            == 1
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE action = 'assignments.unassign'
                """)
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM audit_events
                WHERE action = 'vendor.requirement.revision_applied'
                """)
            )
            == 2
        )
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE action = 'assignments.apply-latest'
                """)
            )
            == 4
        )
