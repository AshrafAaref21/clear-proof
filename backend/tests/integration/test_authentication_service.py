import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.security import verify_password
from app.services.auth import AuthService

_CREDENTIAL = "correct horse battery staple"
_WRONG_CREDENTIAL = "incorrect credential"
_ANY_CREDENTIAL = "any credential"
_NEW_CREDENTIAL = "new secure credential"
_ANOTHER_CREDENTIAL = "another credential"
_EXPIRED_CREDENTIAL = "must not be set"


async def test_authenticate_user_returns_identity_and_records_success(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    email = "Login.User@example.com"
    async with async_session_factory() as session, session.begin():
        auth_service = AuthService(session)
        user_id = await auth_service.register_user(
            email=email,
            password=_CREDENTIAL,
            first_name="Login",
            last_name="User",
        )

    assert user_id is not None
    async with async_session_factory() as session, session.begin():
        authenticated = await AuthService(session).authenticate_user(
            email=" login.user@example.com ",
            password=_CREDENTIAL,
        )

    assert authenticated is not None
    assert authenticated.user_id == user_id
    assert authenticated.session_version == 0
    async with migration_engine.connect() as connection:
        event = (
            await connection.execute(
                text(
                    "SELECT actor_type, actor_id, resource_id, metadata "
                    "FROM security_events WHERE action = 'auth.login' "
                    "AND resource_id = :user_id"
                ),
                {"user_id": user_id},
            )
        ).one()
    assert event.actor_type == "user"
    assert event.actor_id == user_id
    assert event.resource_id == user_id
    assert event.metadata["outcome"] == "success"


async def test_authenticate_user_returns_same_failure_for_unknown_and_wrong_password(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        await AuthService(session).register_user(
            email="known.user@example.com",
            password=_CREDENTIAL,
            first_name="Known",
            last_name="User",
        )

    async with async_session_factory() as session, session.begin():
        wrong_password = await AuthService(session).authenticate_user(
            email="known.user@example.com",
            password=_WRONG_CREDENTIAL,
        )
    async with async_session_factory() as session, session.begin():
        unknown_email = await AuthService(session).authenticate_user(
            email="unknown.user@example.com",
            password=_WRONG_CREDENTIAL,
        )

    assert wrong_password is None
    assert unknown_email is None
    async with migration_engine.connect() as connection:
        outcomes = (
            await connection.execute(
                text(
                    "SELECT actor_type, actor_id, metadata FROM security_events "
                    "WHERE action = 'auth.login' ORDER BY occurred_at, id"
                )
            )
        ).all()
    assert len(outcomes) == 2
    assert all(event.actor_type == "system" for event in outcomes)
    assert all(event.actor_id is None for event in outcomes)
    assert all(event.metadata["outcome"] == "invalid_credentials" for event in outcomes)


async def test_authentication_event_rolls_back_with_caller_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    user_id: UUID | None = None
    with pytest.raises(RuntimeError, match="rollback test"):
        async with async_session_factory() as session, session.begin():
            auth_service = AuthService(session)
            user_id = await auth_service.register_user(
                email="rollback.login@example.com",
                password=_CREDENTIAL,
                first_name="Rollback",
                last_name="Login",
            )
            assert user_id is not None
            authenticated = await auth_service.authenticate_user(
                email="rollback.login@example.com",
                password=_CREDENTIAL,
            )
            assert authenticated is not None
            raise RuntimeError("rollback test")

    assert user_id is not None
    async with migration_engine.connect() as connection:
        event_count = await connection.scalar(
            text(
                "SELECT count(*) FROM security_events WHERE action = 'auth.login' "
                "AND resource_id = :user_id"
            ),
            {"user_id": user_id},
        )
    assert event_count == 0


async def test_authenticate_user_requires_a_caller_owned_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="caller-owned transaction"):
            await AuthService(session).authenticate_user(
                email="user@example.com",
                password=_ANY_CREDENTIAL,
            )


async def test_password_reset_changes_password_and_revokes_refresh_sessions(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    email = "Reset.User@example.com"
    async with async_session_factory() as session, session.begin():
        user_id = await AuthService(session).register_user(
            email=email,
            password=_CREDENTIAL,
            first_name="Reset",
            last_name="User",
        )
        assert user_id is not None
        refresh_session = await AuthService(session).create_refresh_session(user_id)

    async with async_session_factory() as session, session.begin():
        reset_token = await AuthService(session).request_password_reset(email=email)

    assert reset_token is not None
    reset_hash = hashlib.sha256(reset_token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        stored_hash = await connection.scalar(
            text("SELECT token_hash FROM password_reset_tokens WHERE token_hash = :token_hash"),
            {"token_hash": reset_hash},
        )
    assert stored_hash == reset_hash

    async with async_session_factory() as session, session.begin():
        confirmed = await AuthService(session).confirm_password_reset(
            token=reset_token,
            password=_NEW_CREDENTIAL,
        )

    assert confirmed is True
    async with async_session_factory() as session, session.begin():
        old_password = await AuthService(session).authenticate_user(
            email=email,
            password=_CREDENTIAL,
        )
        new_password = await AuthService(session).authenticate_user(
            email=email,
            password=_NEW_CREDENTIAL,
        )

    assert old_password is None
    assert new_password is not None
    async with migration_engine.connect() as connection:
        password_hash = await connection.scalar(
            text("SELECT password_hash FROM users WHERE id = :user_id"),
            {"user_id": user_id},
        )
        session_version = await connection.scalar(
            text("SELECT session_version FROM users WHERE id = :user_id"),
            {"user_id": user_id},
        )
        refresh_revoked = await connection.scalar(
            text("SELECT revoked_at FROM refresh_tokens WHERE token_hash = :token_hash"),
            {"token_hash": hashlib.sha256(refresh_session.token.encode("ascii")).hexdigest()},
        )

    assert password_hash is not None
    assert verify_password(_NEW_CREDENTIAL, password_hash)
    assert session_version == 1
    assert refresh_revoked is not None

    async with async_session_factory() as session, session.begin():
        replayed = await AuthService(session).confirm_password_reset(
            token=reset_token,
            password=_ANOTHER_CREDENTIAL,
        )
    assert replayed is False


async def test_password_reset_rejects_expired_token(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session, session.begin():
        user_id = await AuthService(session).register_user(
            email="expired.reset@example.com",
            password=_CREDENTIAL,
            first_name="Expired",
            last_name="Reset",
        )
        assert user_id is not None
        reset_token = await AuthService(session).request_password_reset(
            email="expired.reset@example.com"
        )

    assert reset_token is not None
    async with async_session_factory() as session, session.begin():
        await session.execute(
            text(
                "UPDATE password_reset_tokens SET expires_at = :expires_at "
                "WHERE token_hash = :token_hash"
            ),
            {
                "expires_at": datetime.now(UTC) - timedelta(minutes=1),
                "token_hash": hashlib.sha256(reset_token.encode("ascii")).hexdigest(),
            },
        )

    async with async_session_factory() as session, session.begin():
        confirmed = await AuthService(session).confirm_password_reset(
            token=reset_token,
            password=_EXPIRED_CREDENTIAL,
        )

    assert confirmed is False


async def test_password_reset_unknown_email_returns_no_reset_token(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session, session.begin():
        reset_token = await AuthService(session).request_password_reset(
            email="unknown.reset@example.com"
        )

    assert reset_token is None
