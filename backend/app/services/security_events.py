from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit import SecurityEvent


async def record_security_event(
    session: AsyncSession,
    *,
    action: str,
    actor_type: Literal["user", "system"],
    actor_id: UUID | None = None,
    resource_type: str | None = None,
    resource_id: UUID | None = None,
    metadata: dict[str, Any] | None = None,
) -> UUID:
    if not session.in_transaction():
        raise RuntimeError("security events must be written inside a caller-owned transaction")

    event_id = uuid4()
    await session.execute(
        insert(SecurityEvent).values(
            id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            event_metadata=metadata or {},
        )
    )
    return event_id
