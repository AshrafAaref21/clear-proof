from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session
from starlette.types import ASGIApp

from app.api.dependencies import AuthenticatedContext, require_action
from app.core.config import get_settings
from app.core.errors import install_problem_handlers
from app.core.policy import Action
from app.core.tokens import create_access_token

_JWT_KEY = "principal-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def principal_client(
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ASGIApp, AsyncClient]]:
    monkeypatch.setenv("JWT_SIGNING_KEY", _JWT_KEY)
    get_settings.cache_clear()

    app = FastAPI()
    app.state.session_factory = async_session_factory
    install_problem_handlers(app)

    @app.get("/test/tenant")
    async def tenant_read(
        context: Annotated[AuthenticatedContext, Depends(require_action(Action.ORG_READ))],
    ) -> dict[str, str | int | None]:
        org_setting = await context.session.scalar(
            text("SELECT current_setting('app.org_id', true)")
        )
        user_setting = await context.session.scalar(
            text("SELECT current_setting('app.user_id', true)")
        )
        visible_memberships = await context.session.scalar(text("SELECT count(*) FROM memberships"))
        return {
            "organization_id": str(context.principal.organization_id),
            "org_setting": org_setting,
            "user_setting": user_setting,
            "visible_memberships": visible_memberships,
        }

    @app.get("/test/manage-members")
    async def members_manage(
        _context: Annotated[AuthenticatedContext, Depends(require_action(Action.MEMBERS_MANAGE))],
    ) -> dict[str, bool]:
        return {"allowed": True}

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client
    finally:
        get_settings.cache_clear()


async def seed_member(
    migration_engine: AsyncEngine,
    *,
    session_version: int = 0,
    is_active: bool = True,
) -> tuple[UUID, UUID]:
    user_id = uuid4()
    organization_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized, session_version
                ) VALUES (
                    :user_id, :email, 'test-hash', 'Test', 'User', 'test', 'user',
                    :session_version
                )
                """),
            {
                "user_id": user_id,
                "email": f"{user_id.hex}@example.com",
                "session_version": session_version,
            },
        )
        await connection.execute(
            text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
            {
                "id": organization_id,
                "name": f"Org {user_id.hex}",
                "domain": f"{user_id.hex}.example.test",
            },
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role, is_active) "
                "VALUES (:organization_id, :user_id, 'compliance_officer', :is_active)"
            ),
            {
                "organization_id": organization_id,
                "user_id": user_id,
                "is_active": is_active,
            },
        )
    return user_id, organization_id


async def test_principal_resolves_membership_and_sets_transaction_local_context(
    principal_client: tuple[ASGIApp, AsyncClient],
    async_engine: AsyncEngine,
    migration_engine: AsyncEngine,
) -> None:
    _app, client = principal_client
    user_id, organization_id = await seed_member(migration_engine, session_version=3)
    token = create_access_token(user_id, 3)

    response = await client.get("/test/tenant", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json() == {
        "organization_id": str(organization_id),
        "org_setting": str(organization_id),
        "user_setting": str(user_id),
        "visible_memberships": 1,
    }
    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT current_setting('app.user_id', true)")) in (
            None,
            "",
        )
        assert await connection.scalar(text("SELECT current_setting('app.org_id', true)")) in (
            None,
            "",
        )


async def test_principal_rejects_stale_session_version(
    principal_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = principal_client
    user_id, _organization_id = await seed_member(migration_engine, session_version=4)
    token = create_access_token(user_id, 3)

    response = await client.get("/test/tenant", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert response.json()["type"] == "urn:clearproof:problem:invalid-access-token"


async def test_inactive_membership_is_denied_by_action_dependency(
    principal_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = principal_client
    user_id, _organization_id = await seed_member(migration_engine, is_active=False)
    token = create_access_token(user_id, 0)

    response = await client.get("/test/tenant", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 403
    assert response.json()["type"] == "urn:clearproof:problem:forbidden"


async def test_membership_role_policy_denies_member_management(
    principal_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = principal_client
    user_id, _organization_id = await seed_member(migration_engine)
    token = create_access_token(user_id, 0)

    response = await client.get(
        "/test/manage-members", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 403
    assert response.json()["type"] == "urn:clearproof:problem:forbidden"


async def test_principal_requires_a_valid_bearer_token(
    principal_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = principal_client

    response = await client.get("/test/tenant")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


async def test_transaction_commit_failure_prevents_success_response(
    principal_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    app, _client = principal_client
    user_id, _organization_id = await seed_member(migration_engine)

    def fail_before_commit(_session: Session) -> None:
        raise RuntimeError("simulated transaction commit failure")

    event.listen(Session, "before_commit", fail_before_commit, once=True)
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(
                "/test/tenant",
                headers={"Authorization": f"Bearer {create_access_token(user_id, 0)}"},
            )
    finally:
        if event.contains(Session, "before_commit", fail_before_commit):
            event.remove(Session, "before_commit", fail_before_commit)

    assert response.status_code == 500
    assert response.json()["type"] == "urn:clearproof:problem:internal-error"
