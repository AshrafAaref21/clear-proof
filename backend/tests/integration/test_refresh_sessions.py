import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.services.auth import AuthService

_CREDENTIAL = "valid test credential"


async def test_refresh_session_stores_only_hash_with_root_family(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        user_id = await auth_service.register_user(
            email="refresh.user@example.com",
            password=_CREDENTIAL,
            first_name="Refresh",
            last_name="User",
        )
    assert user_id is not None

    async with async_session_factory() as session, session.begin():
        created = await AuthService(session).create_refresh_session(user_id)

    stored_hash = hashlib.sha256(created.token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        stored = (
            await connection.execute(
                text(
                    "SELECT id, user_id, family_id, token_hash, expires_at "
                    "FROM refresh_tokens WHERE token_hash = :token_hash"
                ),
                {"token_hash": stored_hash},
            )
        ).one()

    assert stored.token_hash == stored_hash
    assert stored.token_hash != created.token
    assert stored.user_id == user_id
    assert stored.id == stored.family_id
    assert abs((created.expires_at - stored.expires_at).total_seconds()) < 2
    assert timedelta(days=29) < created.expires_at - datetime.now(UTC) <= timedelta(days=30)


async def test_refresh_session_rolls_back_with_caller_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        user_id = await auth_service.register_user(
            email="refresh.rollback@example.com",
            password=_CREDENTIAL,
            first_name="Refresh",
            last_name="Rollback",
        )
    assert user_id is not None

    created_token: str | None = None
    with pytest.raises(RuntimeError, match="rollback test"):
        async with async_session_factory() as session, session.begin():
            created = await AuthService(session).create_refresh_session(user_id)
            created_token = created.token
            raise RuntimeError("rollback test")

    assert created_token is not None
    stored_hash = hashlib.sha256(created_token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        count = await connection.scalar(
            text("SELECT count(*) FROM refresh_tokens WHERE token_hash = :token_hash"),
            {"token_hash": stored_hash},
        )
    assert count == 0


async def test_refresh_session_requires_caller_owned_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="caller-owned transaction"):
            await AuthService(session).create_refresh_session(UUID(int=1))
