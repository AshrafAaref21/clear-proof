from datetime import datetime
from uuid import UUID

from sqlalchemy import desc, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.audit import AuditEvent


class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_organization(
        self,
        organization_id: UUID,
        *,
        limit: int,
        cursor: str | None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        actor_id: UUID | None = None,
        action: str | None = None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
    ) -> tuple[list[AuditEvent], str | None]:
        statement = select(AuditEvent).where(AuditEvent.organization_id == organization_id)
        if resource_type is not None:
            statement = statement.where(AuditEvent.resource_type == resource_type)
        if resource_id is not None:
            statement = statement.where(AuditEvent.resource_id == resource_id)
        if actor_id is not None:
            statement = statement.where(AuditEvent.actor_id == actor_id)
        if action is not None:
            statement = statement.where(AuditEvent.action == action)
        if from_time is not None:
            statement = statement.where(AuditEvent.occurred_at >= from_time)
        if to_time is not None:
            statement = statement.where(AuditEvent.occurred_at <= to_time)

        if cursor is not None:
            position = decode_cursor(cursor)
            if set(position) != {"organization_id", "occurred_at", "id"} or position[
                "organization_id"
            ] != str(organization_id):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                cursor_time = datetime.fromisoformat(position["occurred_at"])
                cursor_id = UUID(position["id"])
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            if cursor_time.tzinfo is None or cursor_time.utcoffset() is None:
                raise InvalidCursor("Invalid pagination cursor")
            statement = statement.where(
                tuple_(AuditEvent.occurred_at, AuditEvent.id) < tuple_(cursor_time, cursor_id)
            )

        statement = statement.order_by(desc(AuditEvent.occurred_at), desc(AuditEvent.id)).limit(
            limit + 1
        )
        events = list((await self._session.scalars(statement)).all())
        has_more = len(events) > limit
        page = events[:limit]
        next_cursor = None
        if has_more and page:
            last_event = page[-1]
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "occurred_at": last_event.occurred_at.isoformat(),
                    "id": str(last_event.id),
                }
            )
        return page, next_cursor
