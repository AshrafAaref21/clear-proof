import hashlib
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.tokens import ACCESS_TOKEN_LIFETIME_SECONDS, decode_access_token
from app.db.redis import create_redis_client
from app.integrations.email import EmailDeliveryError, get_email_sender
from app.main import create_app
from app.schemas.auth import TokenType


class UnavailableRedis:
    async def eval(self, *_args: object) -> object:
        raise RedisError("test Redis outage")


@pytest.fixture
async def registration_client(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ASGIApp, AsyncClient]]:
    monkeypatch.setenv(
        "JWT_SIGNING_KEY", "integration-test-signing-key-with-at-least-32-bytes"
    )
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.auth_registration_limit == 5
    assert settings.auth_registration_window_seconds == 900
    assert settings.auth_login_limit == 10
    assert settings.auth_login_window_seconds == 900

    app = create_app()
    redis_client = create_redis_client(redis_url)
    await redis_client.flushdb()
    app.state.engine = async_engine
    app.state.session_factory = async_session_factory
    app.state.redis = redis_client

    client_ip = f"198.51.100.{uuid4().int % 250 + 1}"
    transport = ASGITransport(app=app, client=(client_ip, 12345))
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client
    finally:
        await redis_client.aclose()
        get_settings.cache_clear()


def registration_payload(email: str) -> dict[str, str]:
    return {
        "email": email,
        "password": "correct horse battery staple",
        "first_name": "Test",
        "last_name": "User",
    }


async def test_registration_returns_same_generic_response_for_new_and_existing_email(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client
    email = f"{uuid4().hex}@example.com"
    payload = registration_payload(email)

    created = await client.post("/api/v1/auth/register", json=payload)
    duplicate = await client.post("/api/v1/auth/register", json=payload)

    assert created.status_code == duplicate.status_code == 202
    assert created.json() == duplicate.json()
    assert email not in created.text
    async with migration_engine.connect() as connection:
        user_count = await connection.scalar(
            text("SELECT count(*) FROM users WHERE email = :email"),
            {"email": email},
        )
        event_count = await connection.scalar(
            text(
                "SELECT count(*) FROM security_events WHERE action = 'auth.registration'"
            )
        )
        membership_count = await connection.scalar(
            text("SELECT count(*) FROM memberships")
        )

    assert user_count == 1
    assert event_count == 2
    assert membership_count == 0


async def test_registration_rate_limits_by_client_ip(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    responses = [
        await client.post(
            "/api/v1/auth/register",
            json=registration_payload(f"{uuid4().hex}@example.com"),
        )
        for _ in range(6)
    ]

    assert [response.status_code for response in responses] == [202] * 5 + [429]
    assert int(responses[-1].headers["retry-after"]) > 0
    assert "email" not in responses[-1].text


async def test_invalid_registration_attempts_are_rate_limited_before_validation(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    responses = [
        await client.post(
            "/api/v1/auth/register",
            json=registration_payload("invalid-email"),
        )
        for _ in range(6)
    ]

    assert [response.status_code for response in responses] == [422] * 5 + [429]
    assert int(responses[-1].headers["retry-after"]) > 0
    assert "invalid-email" not in responses[-1].text


async def test_registration_validation_does_not_echo_invalid_email(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    invalid_email = "private-invalid-address"

    response = await client.post(
        "/api/v1/auth/register",
        json=registration_payload(invalid_email),
    )

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert invalid_email not in response.text


async def test_registration_fails_closed_when_redis_is_unavailable(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    app, client = registration_client
    app.state.redis = UnavailableRedis()

    response = await client.post(
        "/api/v1/auth/register",
        json=registration_payload(f"{uuid4().hex}@example.com"),
    )

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"] == "urn:clearproof:problem:auth-unavailable"


async def test_login_returns_access_token_and_secure_refresh_cookie(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))

    response = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct horse battery staple"},
    )

    assert response.status_code == 200
    assert response.json()["token_type"] == TokenType.BEARER
    assert response.json()["expires_in"] == ACCESS_TOKEN_LIFETIME_SECONDS
    claims = decode_access_token(response.json()["access_token"])
    cookie = response.headers["set-cookie"].lower()
    assert "refresh_token=" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/api/v1/auth" in cookie
    assert "max-age=2592000" in cookie

    async with migration_engine.connect() as connection:
        refresh_hash = await connection.scalar(
            text("SELECT token_hash FROM refresh_tokens WHERE user_id = :user_id"),
            {"user_id": claims.user_id},
        )
    assert refresh_hash is not None
    assert response.cookies["refresh_token"] != refresh_hash


async def test_login_uses_same_401_for_unknown_email_and_bad_password(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    known_email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(known_email))

    wrong_password = await client.post(
        "/api/v1/auth/login",
        json={"email": known_email, "password": "wrong credential"},
    )
    unknown_email = await client.post(
        "/api/v1/auth/login",
        json={"email": f"{uuid4().hex}@example.com", "password": "wrong credential"},
    )

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()
    assert "set-cookie" not in wrong_password.headers
    assert "set-cookie" not in unknown_email.headers


async def test_login_has_its_own_rate_limit_policy(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    responses = [
        await client.post(
            "/api/v1/auth/login",
            json={
                "email": f"{uuid4().hex}@example.com",
                "password": "wrong credential",
            },
        )
        for _ in range(11)
    ]

    assert [response.status_code for response in responses] == [401] * 10 + [429]
    assert int(responses[-1].headers["retry-after"]) > 0


async def test_refresh_rotates_cookie_and_returns_new_access_token(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))
    login_response = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct horse battery staple"},
    )
    old_token = login_response.cookies["refresh_token"]

    refreshed = await client.post("/api/v1/auth/refresh")

    assert refreshed.status_code == 200
    assert refreshed.json()["token_type"] == TokenType.BEARER
    assert refreshed.json()["expires_in"] == ACCESS_TOKEN_LIFETIME_SECONDS
    claims = decode_access_token(refreshed.json()["access_token"])
    new_token = refreshed.cookies["refresh_token"]
    assert new_token != old_token
    assert "httponly" in refreshed.headers["set-cookie"].lower()

    old_hash = hashlib.sha256(old_token.encode("ascii")).hexdigest()
    new_hash = hashlib.sha256(new_token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        old_row = (
            await connection.execute(
                text(
                    "SELECT id, user_id, family_id, replaced_by_id, revoked_at "
                    "FROM refresh_tokens WHERE token_hash = :token_hash"
                ),
                {"token_hash": old_hash},
            )
        ).one()
        new_row = (
            await connection.execute(
                text(
                    "SELECT id, user_id, family_id, revoked_at "
                    "FROM refresh_tokens WHERE token_hash = :token_hash"
                ),
                {"token_hash": new_hash},
            )
        ).one()

    assert old_row.user_id == new_row.user_id == claims.user_id
    assert old_row.family_id == new_row.family_id
    assert old_row.replaced_by_id == new_row.id
    assert old_row.revoked_at is not None
    assert new_row.revoked_at is None


async def test_refresh_reuse_revokes_family_and_bumps_session_version(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))
    login_response = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct horse battery staple"},
    )
    original_token = login_response.cookies["refresh_token"]
    first_refresh = await client.post("/api/v1/auth/refresh")
    assert first_refresh.status_code == 200
    current_token = first_refresh.cookies["refresh_token"]
    client.cookies.set("refresh_token", original_token, path="/api/v1/auth")

    replay = await client.post("/api/v1/auth/refresh")

    assert replay.status_code == 401
    assert replay.json()["type"] == "urn:clearproof:problem:invalid-refresh-token"
    assert "max-age=0" in replay.headers["set-cookie"].lower()
    old_hash = hashlib.sha256(original_token.encode("ascii")).hexdigest()
    current_hash = hashlib.sha256(current_token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        refresh_rows = (
            await connection.execute(
                text(
                    "SELECT revoked_at FROM refresh_tokens "
                    "WHERE token_hash IN (:old_hash, :current_hash)"
                ),
                {"old_hash": old_hash, "current_hash": current_hash},
            )
        ).all()
        session_version = await connection.scalar(
            text("SELECT session_version FROM users WHERE email = :email"),
            {"email": email},
        )
        reuse_events = await connection.scalar(
            text(
                "SELECT count(*) FROM security_events WHERE action = 'auth.refresh_reuse'"
            )
        )

    assert len(refresh_rows) == 2
    assert all(row.revoked_at is not None for row in refresh_rows)
    assert session_version == 1
    assert reuse_events == 1


async def test_refresh_without_cookie_returns_generic_401_and_clears_cookie(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client

    response = await client.post("/api/v1/auth/refresh")

    assert response.status_code == 401
    assert response.json()["type"] == "urn:clearproof:problem:invalid-refresh-token"
    assert "max-age=0" in response.headers["set-cookie"].lower()


async def test_password_reset_request_is_generic_for_known_and_unknown_emails(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client
    known_email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(known_email))

    known = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": known_email},
    )
    unknown = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": f"{uuid4().hex}@example.com"},
    )

    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    assert known_email not in known.text


async def test_password_reset_confirm_rejects_invalid_or_replayed_token(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    _app, client = registration_client

    invalid = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": "invalid-reset-token", "password": "new credential"},
    )

    assert invalid.status_code == 400
    assert invalid.headers["content-type"] == "application/problem+json"
    assert invalid.json()["type"] == (
        "urn:clearproof:problem:invalid-password-reset-token"
    )


async def test_password_reset_delivers_usable_token(
    registration_client: tuple[ASGIApp, AsyncClient],
) -> None:
    app, client = registration_client
    messages: list[tuple[str, str]] = []

    class FakeSender:
        async def send_password_reset(self, email: str, token: str) -> None:
            messages.append((email, token))

    app.dependency_overrides[get_email_sender] = lambda: FakeSender()
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))
    requested = await client.post(
        "/api/v1/auth/password-reset/request", json={"email": email}
    )
    assert requested.status_code == 200
    assert len(messages) == 1
    assert messages[0][0] == email
    assert messages[0][1] not in requested.text
    confirmed = await client.post(
        "/api/v1/auth/password-reset/confirm",
        json={"token": messages[0][1], "password": "new test credential"},
    )
    assert confirmed.status_code == 200


async def test_password_reset_delivery_failure_rolls_back_without_enumeration(
    registration_client: tuple[ASGIApp, AsyncClient], migration_engine: AsyncEngine
) -> None:
    app, client = registration_client

    class FailedSender:
        async def send_password_reset(self, email: str, token: str) -> None:
            raise EmailDeliveryError("unavailable")

    app.dependency_overrides[get_email_sender] = lambda: FailedSender()
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))
    known = await client.post(
        "/api/v1/auth/password-reset/request", json={"email": email}
    )
    unknown = await client.post(
        "/api/v1/auth/password-reset/request",
        json={"email": f"{uuid4().hex}@example.com"},
    )
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json()
    async with migration_engine.connect() as connection:
        count = await connection.scalar(
            text("SELECT count(*) FROM password_reset_tokens")
        )
    assert count == 0


async def test_logout_revokes_only_presented_refresh_family(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client
    email = f"{uuid4().hex}@example.com"
    await client.post("/api/v1/auth/register", json=registration_payload(email))
    first_login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct horse battery staple"},
    )
    second_login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "correct horse battery staple"},
    )
    first_token = first_login.cookies["refresh_token"]
    second_token = second_login.cookies["refresh_token"]
    client.cookies.set("refresh_token", first_token, path="/api/v1/auth")

    response = await client.post("/api/v1/auth/logout")

    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    first_hash = hashlib.sha256(first_token.encode("ascii")).hexdigest()
    second_hash = hashlib.sha256(second_token.encode("ascii")).hexdigest()
    async with migration_engine.connect() as connection:
        tokens = (
            await connection.execute(
                text(
                    "SELECT token_hash, revoked_at FROM refresh_tokens "
                    "WHERE token_hash IN (:first_hash, :second_hash)"
                ),
                {"first_hash": first_hash, "second_hash": second_hash},
            )
        ).all()
        session_version = await connection.scalar(
            text("SELECT session_version FROM users WHERE email = :email"),
            {"email": email},
        )
        logout_events = await connection.scalar(
            text("SELECT count(*) FROM security_events WHERE action = 'auth.logout'")
        )

    token_states = {token.token_hash: token.revoked_at for token in tokens}
    assert token_states[first_hash] is not None
    assert token_states[second_hash] is None
    assert session_version == 0
    assert logout_events == 1


async def test_logout_without_valid_cookie_is_idempotent(
    registration_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = registration_client

    response = await client.post("/api/v1/auth/logout")
    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()

    client.cookies.set("refresh_token", "invalid-token", path="/api/v1/auth")
    invalid_response = await client.post("/api/v1/auth/logout")
    assert invalid_response.status_code == 204
    assert "max-age=0" in invalid_response.headers["set-cookie"].lower()

    async with migration_engine.connect() as connection:
        logout_events = await connection.scalar(
            text("SELECT count(*) FROM security_events WHERE action = 'auth.logout'")
        )
    assert logout_events == 0
