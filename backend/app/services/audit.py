from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.models.audit import AuditEvent
from app.repositories.audit import AuditRepository


@dataclass(frozen=True)
class AuditEventPage:
    items: list[AuditEvent]
    next_cursor: str | None


class AuditService:
    def __init__(self, session: AsyncSession) -> None:
        self._repository = AuditRepository(session)

    async def list_for_principal(
        self,
        principal: Principal,
        *,
        limit: int,
        cursor: str | None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        actor_id: UUID | None = None,
        action: str | None = None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
    ) -> AuditEventPage | None:
        if principal.organization_id is None:
            return None

        items, next_cursor = await self._repository.list_for_organization(
            principal.organization_id,
            limit=limit,
            cursor=cursor,
            resource_type=resource_type,
            resource_id=resource_id,
            actor_id=actor_id,
            action=action,
            from_time=from_time,
            to_time=to_time,
        )
        return AuditEventPage(items=items, next_cursor=next_cursor)
