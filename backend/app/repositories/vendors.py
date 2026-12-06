from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import desc, or_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.vendors import Vendor


class VendorRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        organization_id: UUID,
        *,
        name: str,
        normalized_name: str,
        legal_name: str | None,
        website: str | None,
        external_reference: str | None,
        notes: str | None,
    ) -> Vendor | None:
        statement = (
            insert(Vendor)
            .values(
                id=uuid4(),
                organization_id=organization_id,
                name=name,
                normalized_name=normalized_name,
                legal_name=legal_name,
                website=website,
                external_reference=external_reference,
                notes=notes,
            )
            .on_conflict_do_nothing()
            .returning(Vendor.id)
        )
        vendor_id = await self._session.scalar(statement)
        if vendor_id is None:
            return None
        return await self.get_by_id(organization_id, vendor_id)

    async def get_by_id(self, organization_id: UUID, vendor_id: UUID) -> Vendor | None:
        return await self._session.scalar(
            select(Vendor).where(
                Vendor.organization_id == organization_id,
                Vendor.id == vendor_id,
            )
        )

    async def get_by_id_for_update(self, organization_id: UUID, vendor_id: UUID) -> Vendor | None:
        return await self._session.scalar(
            select(Vendor)
            .where(
                Vendor.organization_id == organization_id,
                Vendor.id == vendor_id,
            )
            .with_for_update()
        )

    async def list_for_organization(
        self,
        organization_id: UUID,
        *,
        limit: int,
        cursor: str | None,
        query: str | None,
        include_archived: bool,
    ) -> tuple[list[Vendor], str | None]:
        statement = select(Vendor).where(Vendor.organization_id == organization_id)
        if not include_archived:
            statement = statement.where(Vendor.archived_at.is_(None))
        if query is not None:
            escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            search_pattern = f"%{escaped_query}%"
            statement = statement.where(
                or_(
                    Vendor.name.ilike(search_pattern, escape="\\"),
                    Vendor.legal_name.ilike(search_pattern, escape="\\"),
                    Vendor.external_reference.ilike(search_pattern, escape="\\"),
                    Vendor.website.ilike(search_pattern, escape="\\"),
                )
            )

        if cursor is not None:
            position = decode_cursor(cursor)
            if set(position) != {"organization_id", "created_at", "id"} or position[
                "organization_id"
            ] != str(organization_id):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                cursor_created_at = datetime.fromisoformat(position["created_at"])
                cursor_id = UUID(position["id"])
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            if cursor_created_at.tzinfo is None or cursor_created_at.utcoffset() is None:
                raise InvalidCursor("Invalid pagination cursor")
            statement = statement.where(
                tuple_(Vendor.created_at, Vendor.id) < tuple_(cursor_created_at, cursor_id)
            )

        statement = statement.order_by(desc(Vendor.created_at), desc(Vendor.id)).limit(limit + 1)
        vendors = list((await self._session.scalars(statement)).all())
        has_more = len(vendors) > limit
        page = vendors[:limit]
        next_cursor = None
        if has_more and page:
            last_vendor = page[-1]
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "created_at": last_vendor.created_at.isoformat(),
                    "id": str(last_vendor.id),
                }
            )
        return page, next_cursor
