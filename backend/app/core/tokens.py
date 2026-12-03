from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from pydantic import SecretStr

from app.core.config import get_settings

_ALGORITHM = "HS256"
ACCESS_TOKEN_LIFETIME_SECONDS = 15 * 60
_ACCESS_TOKEN_LIFETIME = timedelta(seconds=ACCESS_TOKEN_LIFETIME_SECONDS)


class AccessTokenConfigurationError(RuntimeError):
    pass


class InvalidAccessToken(ValueError):
    pass


@dataclass(frozen=True)
class AccessTokenClaims:
    user_id: UUID
    session_version: int
    issued_at: datetime
    expires_at: datetime


def _signing_key(override: SecretStr | None) -> str:
    key = override or get_settings().jwt_signing_key
    if key is None:
        raise AccessTokenConfigurationError("JWT_SIGNING_KEY must be configured")
    secret = key.get_secret_value()
    if len(secret.encode("utf-8")) < 32:
        raise AccessTokenConfigurationError("JWT_SIGNING_KEY must be at least 32 bytes")
    return secret


def create_access_token(
    user_id: UUID,
    session_version: int,
    signing_key: SecretStr | None = None,
) -> str:
    if session_version < 0:
        raise ValueError("session_version must be non-negative")

    issued_at = datetime.now(UTC).replace(microsecond=0)
    expires_at = issued_at + _ACCESS_TOKEN_LIFETIME
    payload = {
        "sub": str(user_id),
        "sv": session_version,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(payload, _signing_key(signing_key), algorithm=_ALGORITHM)


def decode_access_token(token: str, signing_key: SecretStr | None = None) -> AccessTokenClaims:
    try:
        payload = jwt.decode(
            token,
            _signing_key(signing_key),
            algorithms=[_ALGORITHM],
            options={"require": ["sub", "sv", "iat", "exp"]},
        )
        subject = payload["sub"]
        session_version = payload["sv"]
        issued_at = payload["iat"]
        expires_at = payload["exp"]

        if not isinstance(subject, str):
            raise ValueError("sub must be a UUID string")
        if isinstance(session_version, bool) or not isinstance(session_version, int):
            raise ValueError("sv must be an integer")
        if session_version < 0:
            raise ValueError("sv must be non-negative")
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (issued_at, expires_at)
        ):
            raise ValueError("iat and exp must be integer timestamps")

        return AccessTokenClaims(
            user_id=UUID(subject),
            session_version=session_version,
            issued_at=datetime.fromtimestamp(issued_at, UTC),
            expires_at=datetime.fromtimestamp(expires_at, UTC),
        )
    except (jwt.PyJWTError, TypeError, ValueError, OverflowError) as error:
        raise InvalidAccessToken("Invalid access token") from error
