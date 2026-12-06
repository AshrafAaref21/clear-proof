from datetime import datetime
from uuid import UUID

from sqlalchemy import desc, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.vendor_contacts import VendorContact


class VendorContactRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def clear_active_primary(self, organization_id: UUID, vendor_id: UUID) -> None:
        await self._session.execute(
            update(VendorContact)
            .where(
                VendorContact.organization_id == organization_id,
                VendorContact.vendor_id == vendor_id,
                VendorContact.is_primary.is_(True),
                VendorContact.deactivated_at.is_(None),
            )
            .values(is_primary=False)
        )

    async def create(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        *,
        first_name: str,
        last_name: str,
        email: str | None,
        phone: str | None,
        job_title: str | None,
        is_primary: bool,
    ) -> VendorContact:
        contact = VendorContact(
            organization_id=organization_id,
            vendor_id=vendor_id,
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone=phone,
            job_title=job_title,
            is_primary=is_primary,
        )
        self._session.add(contact)
        await self._session.flush()
        await self._session.refresh(contact)
        return contact

    async def get_by_id_for_update(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        contact_id: UUID,
    ) -> VendorContact | None:
        return await self._session.scalar(
            select(VendorContact)
            .where(
                VendorContact.organization_id == organization_id,
                VendorContact.vendor_id == vendor_id,
                VendorContact.id == contact_id,
            )
            .with_for_update()
        )

    async def list_for_vendor(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        *,
        limit: int,
        cursor: str | None,
        include_deactivated: bool,
    ) -> tuple[list[VendorContact], str | None]:
        statement = select(VendorContact).where(
            VendorContact.organization_id == organization_id,
            VendorContact.vendor_id == vendor_id,
        )
        if not include_deactivated:
            statement = statement.where(VendorContact.deactivated_at.is_(None))

        if cursor is not None:
            position = decode_cursor(cursor)
            expected_keys = {"organization_id", "vendor_id", "created_at", "id"}
            if (
                set(position) != expected_keys
                or position["organization_id"] != str(organization_id)
                or position["vendor_id"] != str(vendor_id)
            ):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                cursor_created_at = datetime.fromisoformat(position["created_at"])
                cursor_id = UUID(position["id"])
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            if cursor_created_at.tzinfo is None or cursor_created_at.utcoffset() is None:
                raise InvalidCursor("Invalid pagination cursor")
            statement = statement.where(
                tuple_(VendorContact.created_at, VendorContact.id)
                < tuple_(cursor_created_at, cursor_id)
            )

        statement = statement.order_by(
            desc(VendorContact.created_at), desc(VendorContact.id)
        ).limit(limit + 1)
        contacts = list((await self._session.scalars(statement)).all())
        has_more = len(contacts) > limit
        page = contacts[:limit]
        next_cursor = None
        if has_more and page:
            last_contact = page[-1]
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "vendor_id": str(vendor_id),
                    "created_at": last_contact.created_at.isoformat(),
                    "id": str(last_contact.id),
                }
            )
        return page, next_cursor
