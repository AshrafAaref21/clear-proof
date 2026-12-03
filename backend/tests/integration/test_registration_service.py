from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.security import verify_password
from app.services.auth import AuthService

_CREDENTIAL = "correct horse battery staple"


async def test_register_user_creates_global_account_and_security_event(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        user_id = await auth_service.register_user(
            email="  Alice@Example.Test  ",
            password=_CREDENTIAL,
            first_name="  Alice ",
            last_name=" Example ",
        )
        assert isinstance(user_id, UUID)

    async with migration_engine.connect() as connection:
        user = (
            await connection.execute(
                text("""
                    SELECT email, password_hash, first_name, last_name,
                           first_name_normalized, last_name_normalized
                    FROM users WHERE id = :user_id
                    """),
                {"user_id": user_id},
            )
        ).one()
        membership_count = await connection.scalar(
            text("SELECT count(*) FROM memberships WHERE user_id = :user_id"),
            {"user_id": user_id},
        )
        event_count = await connection.scalar(
            text(
                "SELECT count(*) FROM security_events "
                "WHERE action = 'auth.registration' AND resource_id = :user_id"
            ),
            {"user_id": user_id},
        )

    assert user.email == "alice@example.test"
    assert user.first_name == "Alice"
    assert user.last_name == "Example"
    assert user.first_name_normalized == "alice"
    assert user.last_name_normalized == "example"
    assert user.password_hash != _CREDENTIAL
    assert verify_password(_CREDENTIAL, user.password_hash)
    assert membership_count == 0
    assert event_count == 1


async def test_register_user_handles_case_insensitive_duplicate_email(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        first_user_id = await auth_service.register_user(
            email="Alice@Example.Test",
            password=_CREDENTIAL,
            first_name="Alice",
            last_name="Example",
        )

    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        duplicate_user_id = await auth_service.register_user(
            email=" alice@example.test ",
            password=_CREDENTIAL,
            first_name="Other",
            last_name="Name",
        )

    async with migration_engine.connect() as connection:
        user_count = await connection.scalar(
            text("SELECT count(*) FROM users WHERE email = 'alice@example.test'")
        )
        event_count = await connection.scalar(
            text("SELECT count(*) FROM security_events WHERE action = 'auth.registration'")
        )

    assert first_user_id is not None
    assert duplicate_user_id is None
    assert user_count == 1
    assert event_count == 2


async def test_registration_and_event_roll_back_together(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    user_id: UUID | None = None
    with pytest.raises(RuntimeError, match="rollback test"):
        async with async_session_factory() as session, session.begin():
            auth_service = AuthService(session)
            user_id = await auth_service.register_user(
                email="rollback@example.test",
                password=_CREDENTIAL,
                first_name="Rollback",
                last_name="Test",
            )
            raise RuntimeError("rollback test")

    assert user_id is not None
    async with migration_engine.connect() as connection:
        user_count = await connection.scalar(
            text("SELECT count(*) FROM users WHERE id = :user_id"),
            {"user_id": user_id},
        )
        event_count = await connection.scalar(
            text(
                "SELECT count(*) FROM security_events "
                "WHERE action = 'auth.registration' AND resource_id = :user_id"
            ),
            {"user_id": user_id},
        )

    assert user_count == 0
    assert event_count == 0


async def test_register_user_requires_a_caller_owned_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="caller-owned transaction"):
            await AuthService(session).register_user(
                email="user@example.test",
                password=_CREDENTIAL,
                first_name="Test",
                last_name="User",
            )
