from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.identity import User
from app.models.organizations import Membership, Organization


class OrganizationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, organization_id: UUID) -> Organization | None:
        return await self._session.scalar(
            select(Organization).where(Organization.id == organization_id)
        )

    async def get_by_id_for_update(self, organization_id: UUID) -> Organization | None:
        return await self._session.scalar(
            select(Organization).where(Organization.id == organization_id).with_for_update()
        )

    async def list_members(
        self,
        organization_id: UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[tuple[User, Membership]], str | None]:
        statement = (
            select(User, Membership)
            .join(Membership, Membership.user_id == User.id)
            .where(Membership.organization_id == organization_id)
        )
        if cursor is not None:
            position = decode_cursor(cursor)
            expected_keys = {
                "organization_id",
                "last_name_normalized",
                "first_name_normalized",
                "user_id",
            }
            if set(position) != expected_keys or position["organization_id"] != str(
                organization_id
            ):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                cursor_user_id = UUID(position["user_id"])
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            statement = statement.where(
                tuple_(
                    User.last_name_normalized,
                    User.first_name_normalized,
                    User.id,
                )
                > tuple_(
                    position["last_name_normalized"],
                    position["first_name_normalized"],
                    cursor_user_id,
                )
            )

        statement = statement.order_by(
            User.last_name_normalized,
            User.first_name_normalized,
            User.id,
        ).limit(limit + 1)
        result = await self._session.execute(statement)
        rows = [(row[0], row[1]) for row in result.all()]
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        next_cursor = None
        if has_more and page_rows:
            last_user, _last_membership = page_rows[-1]
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "last_name_normalized": last_user.last_name_normalized,
                    "first_name_normalized": last_user.first_name_normalized,
                    "user_id": str(last_user.id),
                }
            )
        return page_rows, next_cursor
