import json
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

_JWT_KEY = "audit-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def audit_client(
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


async def test_audit_list_is_filtered_paginated_and_tenant_scoped(
    audit_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = audit_client
    user_ids = (uuid4(), uuid4())
    organization_ids = (uuid4(), uuid4())
    timestamps = [datetime.now(UTC) - timedelta(minutes=3 - offset) for offset in range(3)]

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
                        :user_id, :email, 'test-hash', 'Audit', 'Reader', 'audit', 'reader'
                    )
                    """),
                {"user_id": user_id, "email": f"audit{index}@example.com"},
            )
            await connection.execute(
                text(
                    "INSERT INTO organizations (id, name, domain) "
                    "VALUES (:organization_id, :name, :domain)"
                ),
                {
                    "organization_id": organization_id,
                    "name": f"Audit Org {index}",
                    "domain": f"audit{index}.example.com",
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO memberships (organization_id, user_id, role) "
                    "VALUES (:organization_id, :user_id, 'read_only')"
                ),
                {"organization_id": organization_id, "user_id": user_id},
            )

        for index, occurred_at in enumerate(timestamps):
            await connection.execute(
                text("""
                    INSERT INTO audit_events (
                        organization_id, actor_type, actor_id, action,
                        resource_type, resource_id, occurred_at, metadata
                    ) VALUES (
                        :organization_id, 'user', :actor_id, :action,
                        :resource_type, :resource_id, :occurred_at, :metadata
                    )
                    """),
                {
                    "organization_id": organization_ids[0],
                    "actor_id": user_ids[0],
                    "action": "vendor.reviewed" if index < 2 else "other.action",
                    "resource_type": "vendor",
                    "resource_id": uuid4(),
                    "occurred_at": occurred_at,
                    "metadata": json.dumps({"sequence": index}),
                },
            )

        await connection.execute(
            text("""
                INSERT INTO audit_events (
                    organization_id, actor_type, actor_id, action,
                    resource_type, resource_id, occurred_at, metadata
                ) VALUES (
                    :organization_id, 'user', :actor_id, 'vendor.reviewed',
                    'vendor', :resource_id, :occurred_at, '{}'::jsonb
                )
                """),
            {
                "organization_id": organization_ids[1],
                "actor_id": user_ids[1],
                "resource_id": uuid4(),
                "occurred_at": datetime.now(UTC),
            },
        )

    token = create_access_token(user_ids[0], 0)
    query = {
        "limit": 1,
        "resource_type": "vendor",
        "actor_id": str(user_ids[0]),
        "action": "vendor.reviewed",
        "from": (timestamps[0] - timedelta(seconds=1)).isoformat(),
        "to": (timestamps[1] + timedelta(seconds=1)).isoformat(),
    }
    headers = {"Authorization": f"Bearer {token}"}

    first_page = await client.get("/api/v1/audit-events", params=query, headers=headers)

    assert first_page.status_code == 200
    first_body = first_page.json()
    assert len(first_body["items"]) == 1
    assert first_body["items"][0]["organization_id"] == str(organization_ids[0])
    assert first_body["items"][0]["action"] == "vendor.reviewed"
    assert first_body["items"][0]["metadata"]["sequence"] == 1
    assert first_body["next_cursor"]

    second_page = await client.get(
        "/api/v1/audit-events",
        params={**query, "cursor": first_body["next_cursor"]},
        headers=headers,
    )

    assert second_page.status_code == 200
    second_body = second_page.json()
    assert len(second_body["items"]) == 1
    assert second_body["items"][0]["organization_id"] == str(organization_ids[0])
    assert second_body["items"][0]["metadata"]["sequence"] == 0
    assert second_body["next_cursor"] is None


async def test_audit_list_rejects_invalid_cursor(
    audit_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = audit_client
    user_id, organization_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'cursor@example.com', 'test-hash',
                    'Cursor', 'User', 'cursor', 'user'
                )
                """),
            {"user_id": user_id},
        )
        await connection.execute(
            text(
                "INSERT INTO organizations (id, name, domain) "
                "VALUES (:id, 'Cursor Org', 'cursor.example.com')"
            ),
            {"id": organization_id},
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role) "
                "VALUES (:organization_id, :user_id, 'read_only')"
            ),
            {"organization_id": organization_id, "user_id": user_id},
        )

    token = create_access_token(user_id, 0)
    response = await client.get(
        "/api/v1/audit-events?limit=10&cursor=invalid",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 400
    assert response.json()["type"] == "urn:clearproof:problem:invalid-cursor"
