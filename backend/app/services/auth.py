import hashlib
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password, verify_password
from app.models.identity import PasswordResetToken, RefreshToken, User
from app.services.security_events import record_security_event

_DUMMY_VERIFIER = (
    "$argon2id$v=19$m=65536,t=3,p=4$PsR4STPLLU4TkctesdSvSw$"
    "3gm8jfZJRKPvm8sKwI5zQcFFhcAJwH2UMCFjiiRBqD4"
)
REFRESH_TOKEN_LIFETIME_SECONDS = 30 * 24 * 60 * 60
_REFRESH_TOKEN_LIFETIME = timedelta(seconds=REFRESH_TOKEN_LIFETIME_SECONDS)
PASSWORD_RESET_TOKEN_LIFETIME_SECONDS = 30 * 60
_PASSWORD_RESET_TOKEN_LIFETIME = timedelta(seconds=PASSWORD_RESET_TOKEN_LIFETIME_SECONDS)


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: UUID
    session_version: int


@dataclass(frozen=True)
class CreatedRefreshSession:
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class _RefreshSessionMaterial:
    id: UUID
    user_id: UUID
    family_id: UUID
    token: str
    token_hash: str
    expires_at: datetime


@dataclass(frozen=True)
class RotatedRefreshSession:
    authenticated_user: AuthenticatedUser
    refresh_session: CreatedRefreshSession


class AuthService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _require_transaction(self, operation: str) -> None:
        if not self._session.in_transaction():
            raise RuntimeError(f"{operation} must run inside a caller-owned transaction")

    async def register_user(
        self,
        *,
        email: str,
        password: str,
        first_name: str,
        last_name: str,
    ) -> UUID | None:
        self._require_transaction("registration")

        display_email = email.strip()
        display_first_name = first_name.strip()
        display_last_name = last_name.strip()
        if not display_email or not password or not display_first_name or not display_last_name:
            raise ValueError("email, password, first_name, and last_name are required")

        normalized_email = display_email.casefold()
        normalized_first_name = unicodedata.normalize("NFKC", display_first_name).casefold()
        normalized_last_name = unicodedata.normalize("NFKC", display_last_name).casefold()
        user_id = uuid4()

        statement = (
            insert(User)
            .values(
                id=user_id,
                email=normalized_email,
                password_hash=hash_password(password),
                first_name=display_first_name,
                last_name=display_last_name,
                first_name_normalized=normalized_first_name,
                last_name_normalized=normalized_last_name,
            )
            .on_conflict_do_nothing(constraint="uq_users_email")
            .returning(User.id)
        )
        result = await self._session.execute(statement)
        created_user_id = result.scalar_one_or_none()

        await record_security_event(
            self._session,
            action="auth.registration",
            actor_type="system",
            resource_type="user",
            resource_id=created_user_id,
        )
        return created_user_id

    async def authenticate_user(
        self,
        *,
        email: str,
        password: str,
    ) -> AuthenticatedUser | None:
        self._require_transaction("authentication")

        normalized_email = email.strip().casefold()
        user = await self._session.scalar(select(User).where(User.email == normalized_email))
        # Verify a dummy hash for unknown emails to reduce timing-based account discovery.
        password_hash = user.password_hash if user is not None else _DUMMY_VERIFIER
        password_matches = verify_password(password, password_hash)

        if user is None or not password_matches:
            await record_security_event(
                self._session,
                action="auth.login",
                actor_type="system",
                metadata={"outcome": "invalid_credentials"},
            )
            return None

        await record_security_event(
            self._session,
            action="auth.login",
            actor_type="user",
            actor_id=user.id,
            resource_type="user",
            resource_id=user.id,
            metadata={"outcome": "success"},
        )
        return AuthenticatedUser(
            user_id=user.id,
            session_version=user.session_version,
        )

    async def create_refresh_session(self, user_id: UUID) -> CreatedRefreshSession:
        self._require_transaction("refresh session creation")
        created = self._new_refresh_session(user_id, family_id=None)
        self._session.add(
            RefreshToken(
                id=created.id,
                user_id=created.user_id,
                family_id=created.family_id,
                token_hash=created.token_hash,
                expires_at=created.expires_at,
            )
        )
        return CreatedRefreshSession(token=created.token, expires_at=created.expires_at)

    async def rotate_refresh_session(self, token: str) -> RotatedRefreshSession | None:
        self._require_transaction("refresh session rotation")
        if not token:
            return None

        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        existing_token = await self._session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        if existing_token is None:
            return None

        user = await self._session.scalar(
            select(User).where(User.id == existing_token.user_id).with_for_update()
        )
        if user is None:
            return None

        existing_token = await self._session.scalar(
            select(RefreshToken).where(RefreshToken.id == existing_token.id).with_for_update()
        )
        if existing_token is None:
            return None

        now = datetime.now(UTC)
        if existing_token.revoked_at is not None or existing_token.replaced_by_id is not None:
            await self._session.execute(
                update(RefreshToken)
                .where(
                    RefreshToken.user_id == existing_token.user_id,
                    RefreshToken.family_id == existing_token.family_id,
                )
                .values(revoked_at=func.coalesce(RefreshToken.revoked_at, now))
            )
            user.session_version += 1
            await record_security_event(
                self._session,
                action="auth.refresh_reuse",
                actor_type="user",
                actor_id=user.id,
                resource_type="refresh_token",
                resource_id=existing_token.id,
                metadata={"outcome": "family_revoked"},
            )
            return None

        if existing_token.expires_at <= now:
            existing_token.revoked_at = now
            await record_security_event(
                self._session,
                action="auth.refresh_expired",
                actor_type="user",
                actor_id=user.id,
                resource_type="refresh_token",
                resource_id=existing_token.id,
                metadata={"outcome": "expired"},
            )
            return None

        created = self._new_refresh_session(user.id, existing_token.family_id)
        self._session.add(
            RefreshToken(
                id=created.id,
                user_id=user.id,
                family_id=existing_token.family_id,
                token_hash=created.token_hash,
                expires_at=created.expires_at,
            )
        )
        await self._session.flush()
        existing_token.replaced_by_id = created.id
        existing_token.revoked_at = now

        await record_security_event(
            self._session,
            action="auth.refresh",
            actor_type="user",
            actor_id=user.id,
            resource_type="refresh_token",
            resource_id=created.id,
            metadata={"outcome": "rotated"},
        )
        return RotatedRefreshSession(
            authenticated_user=AuthenticatedUser(
                user_id=user.id,
                session_version=user.session_version,
            ),
            refresh_session=CreatedRefreshSession(
                token=created.token,
                expires_at=created.expires_at,
            ),
        )

    async def request_password_reset(self, *, email: str) -> str | None:
        self._require_transaction("password reset request")

        normalized_email = email.strip().casefold()
        user = await self._session.scalar(select(User).where(User.email == normalized_email))
        if user is None:
            await record_security_event(
                self._session,
                action="auth.password_reset.request",
                actor_type="system",
                metadata={"outcome": "unknown_user"},
            )
            return None

        now = datetime.now(UTC)
        await self._session.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.used_at.is_(None),
            )
            .values(used_at=func.coalesce(PasswordResetToken.used_at, now))
        )

        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        self._session.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=token_hash,
                expires_at=now + _PASSWORD_RESET_TOKEN_LIFETIME,
            )
        )
        await record_security_event(
            self._session,
            action="auth.password_reset.request",
            actor_type="user",
            actor_id=user.id,
            resource_type="user",
            resource_id=user.id,
            metadata={"outcome": "issued"},
        )
        return token

    async def confirm_password_reset(self, *, token: str, password: str) -> bool:
        self._require_transaction("password reset confirmation")
        if not token or not password:
            return False

        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        reset_token = await self._session.scalar(
            select(PasswordResetToken)
            .where(PasswordResetToken.token_hash == token_hash)
            .with_for_update()
        )
        if reset_token is None:
            return False

        now = datetime.now(UTC)
        if reset_token.used_at is not None or reset_token.expires_at <= now:
            return False

        user = await self._session.scalar(
            select(User).where(User.id == reset_token.user_id).with_for_update()
        )
        if user is None:
            return False

        reset_token.used_at = now
        user.password_hash = hash_password(password)
        user.session_version += 1
        await self._session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(revoked_at=func.coalesce(RefreshToken.revoked_at, now))
        )
        await record_security_event(
            self._session,
            action="auth.password_reset.confirm",
            actor_type="user",
            actor_id=user.id,
            resource_type="user",
            resource_id=user.id,
            metadata={"outcome": "success"},
        )
        return True

    async def logout(self, token: str | None) -> None:
        self._require_transaction("logout")
        if not token:
            return

        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        refresh_token = await self._session.scalar(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        )
        if refresh_token is None:
            return

        now = datetime.now(UTC)
        await self._session.execute(
            update(RefreshToken)
            .where(
                RefreshToken.user_id == refresh_token.user_id,
                RefreshToken.family_id == refresh_token.family_id,
            )
            .values(revoked_at=func.coalesce(RefreshToken.revoked_at, now))
        )
        await record_security_event(
            self._session,
            action="auth.logout",
            actor_type="user",
            actor_id=refresh_token.user_id,
            resource_type="refresh_token",
            resource_id=refresh_token.id,
            metadata={"outcome": "family_revoked"},
        )

    def _new_refresh_session(
        self, user_id: UUID, family_id: UUID | None
    ) -> _RefreshSessionMaterial:
        token_id = uuid4()
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        expires_at = datetime.now(UTC) + _REFRESH_TOKEN_LIFETIME
        return _RefreshSessionMaterial(
            id=token_id,
            user_id=user_id,
            family_id=family_id or token_id,
            token=token,
            token_hash=token_hash,
            expires_at=expires_at,
        )
