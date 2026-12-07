import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.organizations import IdempotencyKey

IDEMPOTENCY_RETENTION = timedelta(hours=24)
IDEMPOTENCY_KEY_MAX_LENGTH = 255


class IdempotencyKeyConflict(ValueError):
    pass


class IdempotencyKeyTooLong(ValueError):
    pass


def validate_idempotency_key_length(key: str) -> None:
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:
        raise IdempotencyKeyTooLong("Idempotency key is too long")


class IdempotencyService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_replay(
        self,
        *,
        organization_id: UUID,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
    ) -> IdempotencyKey | None:
        lock_material = "\x1f".join((str(organization_id), action, idempotency_key)).encode()
        lock_id = int.from_bytes(
            hashlib.sha256(lock_material).digest()[:8],
            byteorder="big",
            signed=True,
        )
        await self._session.scalar(select(func.pg_advisory_xact_lock(lock_id)))

        request_hash = self._request_hash(payload)
        row = await self._session.scalar(
            select(IdempotencyKey)
            .where(
                IdempotencyKey.organization_id == organization_id,
                IdempotencyKey.action == action,
                IdempotencyKey.key == idempotency_key,
            )
            .with_for_update()
        )
        if row is None:
            return None
        if row.expires_at <= datetime.now(UTC):
            await self._session.delete(row)
            await self._session.flush()
            return None
        if row.request_hash != request_hash:
            raise IdempotencyKeyConflict
        return row

    def store_response(
        self,
        *,
        organization_id: UUID,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
        status_code: int,
        response_body: dict[str, object],
    ) -> None:
        self._session.add(
            IdempotencyKey(
                organization_id=organization_id,
                key=idempotency_key,
                action=action,
                request_hash=self._request_hash(payload),
                status_code=status_code,
                response_body=response_body,
                expires_at=datetime.now(UTC) + IDEMPOTENCY_RETENTION,
            )
        )

    @staticmethod
    def _request_hash(payload: dict[str, object]) -> str:
        serialized_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(serialized_payload.encode("utf-8")).hexdigest()
