from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.models.audit import AuditEvent
from app.models.organizations import IdempotencyKey
from app.models.vendor_contacts import VendorContact
from app.repositories.vendor_contacts import VendorContactRepository
from app.repositories.vendors import VendorRepository
from app.services.idempotency import IdempotencyService


class VendorContactOrganizationMissing(ValueError):
    pass


class VendorContactNameRequired(ValueError):
    pass


class VendorContactReachabilityRequired(ValueError):
    pass


class VendorContactVendorArchived(ValueError):
    pass


class VendorContactDeactivated(ValueError):
    pass


@dataclass(frozen=True)
class VendorContactPage:
    items: list[VendorContact]
    next_cursor: str | None


class VendorContactService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._vendors = VendorRepository(session)
        self._contacts = VendorContactRepository(session)
        self._idempotency = IdempotencyService(session)

    async def get_idempotency_replay(
        self,
        principal: Principal,
        *,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
    ) -> IdempotencyKey | None:
        return await self._idempotency.get_replay(
            organization_id=self._organization_id(principal),
            action=action,
            idempotency_key=idempotency_key,
            payload=payload,
        )

    def store_idempotency_response(
        self,
        principal: Principal,
        *,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
        status_code: int,
        response_body: dict[str, object],
    ) -> None:
        self._idempotency.store_response(
            organization_id=self._organization_id(principal),
            action=action,
            idempotency_key=idempotency_key,
            payload=payload,
            status_code=status_code,
            response_body=response_body,
        )

    async def create_contact(
        self,
        principal: Principal,
        vendor_id: UUID,
        *,
        first_name: str,
        last_name: str,
        email: str | None,
        phone: str | None,
        job_title: str | None,
        is_primary: bool,
    ) -> VendorContact | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor contact creation requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._vendors.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise VendorContactVendorArchived

        normalized_first_name = first_name.strip()
        normalized_last_name = last_name.strip()
        if not normalized_first_name or not normalized_last_name:
            raise VendorContactNameRequired
        normalized_email = email.strip() if email is not None else None
        normalized_phone = phone.strip() if phone is not None else None
        normalized_job_title = job_title.strip() if job_title is not None else None
        if not normalized_email and not normalized_phone:
            raise VendorContactReachabilityRequired

        if is_primary:
            await self._contacts.clear_active_primary(organization_id, vendor_id)
        contact = await self._contacts.create(
            organization_id,
            vendor_id,
            first_name=normalized_first_name,
            last_name=normalized_last_name,
            email=normalized_email or None,
            phone=normalized_phone or None,
            job_title=normalized_job_title or None,
            is_primary=is_primary,
        )
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.contact.created",
                resource_type="vendor_contact",
                resource_id=contact.id,
            )
        )
        return contact

    async def deactivate_contact(
        self,
        principal: Principal,
        vendor_id: UUID,
        contact_id: UUID,
    ) -> VendorContact | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor contact deactivation requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._vendors.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise VendorContactVendorArchived

        contact = await self._contacts.get_by_id_for_update(organization_id, vendor_id, contact_id)
        if contact is None or contact.deactivated_at is not None:
            return contact

        contact.deactivated_at = datetime.now(UTC)
        await self._session.flush()
        await self._session.refresh(contact)
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.contact.deactivated",
                resource_type="vendor_contact",
                resource_id=contact.id,
            )
        )
        return contact

    async def update_contact(
        self,
        principal: Principal,
        vendor_id: UUID,
        contact_id: UUID,
        *,
        changes: dict[str, object],
    ) -> VendorContact | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor contact update requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._vendors.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise VendorContactVendorArchived

        contact = await self._contacts.get_by_id_for_update(organization_id, vendor_id, contact_id)
        if contact is None:
            return None
        if contact.deactivated_at is not None:
            raise VendorContactDeactivated

        allowed_fields = {
            "first_name",
            "last_name",
            "email",
            "phone",
            "job_title",
            "is_primary",
        }
        if not changes.keys() <= allowed_fields:
            raise ValueError("unsupported vendor contact update field")
        if not changes:
            return contact

        values: dict[str, object] = {}
        for field_name in ("first_name", "last_name"):
            if field_name in changes:
                value = changes[field_name]
                if not isinstance(value, str) or not value.strip():
                    raise VendorContactNameRequired
                values[field_name] = value.strip()

        for field_name in ("email", "phone", "job_title"):
            if field_name in changes:
                value = changes[field_name]
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{field_name} must be a string or null")
                values[field_name] = value.strip() or None if value is not None else None

        if "is_primary" in changes:
            primary_value = changes["is_primary"]
            if not isinstance(primary_value, bool):
                raise ValueError("is_primary must be a boolean")
            values["is_primary"] = primary_value

        candidate_email = values.get("email", contact.email)
        candidate_phone = values.get("phone", contact.phone)
        if not candidate_email and not candidate_phone:
            raise VendorContactReachabilityRequired

        changed_fields = sorted(
            field_name
            for field_name, value in values.items()
            if getattr(contact, field_name) != value
        )
        if not changed_fields:
            return contact

        if values.get("is_primary") is True and not contact.is_primary:
            await self._contacts.clear_active_primary(organization_id, vendor_id)
        for field_name, value in values.items():
            setattr(contact, field_name, value)

        await self._session.flush()
        await self._session.refresh(contact)
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.contact.updated",
                resource_type="vendor_contact",
                resource_id=contact.id,
                event_metadata={"changed_fields": changed_fields},
            )
        )
        return contact

    async def list_for_vendor(
        self,
        principal: Principal,
        vendor_id: UUID,
        *,
        limit: int,
        cursor: str | None,
        include_deactivated: bool,
    ) -> VendorContactPage | None:
        organization_id = self._organization_id(principal)
        if limit < 1:
            raise ValueError("limit must be positive")
        vendor = await self._vendors.get_by_id(organization_id, vendor_id)
        if vendor is None:
            return None
        contacts, next_cursor = await self._contacts.list_for_vendor(
            organization_id,
            vendor_id,
            limit=limit,
            cursor=cursor,
            include_deactivated=include_deactivated,
        )
        return VendorContactPage(items=contacts, next_cursor=next_cursor)

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if (
            principal.organization_id is None
            or not principal.membership_active
            or principal.membership_role is None
        ):
            raise VendorContactOrganizationMissing("an active organization membership is required")
        return principal.organization_id
