from datetime import timedelta
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.core.tokens import (
    AccessTokenConfigurationError,
    InvalidAccessToken,
    create_access_token,
    decode_access_token,
)

_SIGNING_KEY = SecretStr("unit-test-signing-key-with-at-least-32-bytes")


def test_access_token_round_trips_required_claims_and_fifteen_minute_lifetime() -> None:
    user_id = uuid4()

    token = create_access_token(user_id, 4, _SIGNING_KEY)
    claims = decode_access_token(token, _SIGNING_KEY)

    assert claims.user_id == user_id
    assert claims.session_version == 4
    assert claims.expires_at - claims.issued_at == timedelta(minutes=15)


def test_access_token_rejects_an_expired_token() -> None:
    token = jwt.encode(
        {"sub": str(uuid4()), "sv": 1, "iat": 1, "exp": 2},
        _SIGNING_KEY.get_secret_value(),
        algorithm="HS256",
    )

    with pytest.raises(InvalidAccessToken):
        decode_access_token(token, _SIGNING_KEY)


def test_access_token_rejects_a_wrong_signing_key() -> None:
    token = create_access_token(uuid4(), 0, _SIGNING_KEY)

    with pytest.raises(InvalidAccessToken):
        decode_access_token(
            token, SecretStr("different-unit-test-signing-key-with-at-least-32-bytes")
        )


@pytest.mark.parametrize("token", ["not-a-token", ""])
def test_access_token_rejects_malformed_values(token: str) -> None:
    with pytest.raises(InvalidAccessToken):
        decode_access_token(token, _SIGNING_KEY)


def test_access_token_requires_a_configured_signing_key(monkeypatch) -> None:
    monkeypatch.setenv("JWT_SIGNING_KEY", "")
    monkeypatch.setenv("APP_ENV", "test")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        with pytest.raises(AccessTokenConfigurationError):
            create_access_token(uuid4(), 0)
    finally:
        get_settings.cache_clear()
