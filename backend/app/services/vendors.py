from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.models.audit import AuditEvent
from app.models.organizations import IdempotencyKey
from app.models.vendors import Vendor
from app.repositories.vendors import VendorRepository
from app.services.idempotency import IdempotencyService


class VendorOrganizationMissing(ValueError):
    pass


class VendorNameRequired(ValueError):
    pass


class VendorConflict(ValueError):
    pass


class VendorArchived(ValueError):
    pass


@dataclass(frozen=True)
class VendorPage:
    items: list[Vendor]
    next_cursor: str | None


class VendorService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = VendorRepository(session)
        self._idempotency = IdempotencyService(session)

    async def get_idempotency_replay(
        self,
        principal: Principal,
        *,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
    ) -> IdempotencyKey | None:
        organization_id = self._organization_id(principal)
        return await self._idempotency.get_replay(
            organization_id=organization_id,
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

    async def create_vendor(
        self,
        principal: Principal,
        *,
        name: str,
        legal_name: str | None,
        website: str | None,
        external_reference: str | None,
        notes: str | None,
    ) -> Vendor:
        if not self._session.in_transaction():
            raise RuntimeError("vendor creation requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        normalized_name = name.strip()
        if not normalized_name:
            raise VendorNameRequired

        normalized_legal_name = legal_name.strip() if legal_name is not None else None
        normalized_external_reference = (
            external_reference.strip() if external_reference is not None else None
        )
        vendor = await self._repository.create(
            organization_id,
            name=normalized_name,
            normalized_name=normalized_name.casefold(),
            legal_name=normalized_legal_name or None,
            website=website,
            external_reference=normalized_external_reference or None,
            notes=notes,
        )
        if vendor is None:
            raise VendorConflict

        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.created",
                resource_type="vendor",
                resource_id=vendor.id,
            )
        )
        return vendor

    async def update_vendor(
        self,
        principal: Principal,
        vendor_id: UUID,
        *,
        changes: dict[str, object],
    ) -> Vendor | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor update requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._repository.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise VendorArchived

        allowed_fields = {
            "name",
            "legal_name",
            "website",
            "external_reference",
            "notes",
        }
        if not changes.keys() <= allowed_fields:
            raise ValueError("unsupported vendor update field")

        if "name" in changes:
            raw_name = changes["name"]
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise VendorNameRequired
            vendor.name = raw_name.strip()
            vendor.normalized_name = vendor.name.casefold()

        if "legal_name" in changes:
            legal_name = changes["legal_name"]
            if legal_name is not None and not isinstance(legal_name, str):
                raise ValueError("legal_name must be a string or null")
            vendor.legal_name = legal_name.strip() or None if legal_name is not None else None

        if "website" in changes:
            website = changes["website"]
            if website is not None and not isinstance(website, str):
                raise ValueError("website must be a string or null")
            vendor.website = website

        if "external_reference" in changes:
            external_reference = changes["external_reference"]
            if external_reference is not None and not isinstance(external_reference, str):
                raise ValueError("external_reference must be a string or null")
            vendor.external_reference = (
                external_reference.strip() or None if external_reference is not None else None
            )

        if "notes" in changes:
            notes = changes["notes"]
            if notes is not None and not isinstance(notes, str):
                raise ValueError("notes must be a string or null")
            vendor.notes = notes

        try:
            await self._session.flush()
        except IntegrityError as error:
            if _has_vendor_constraint(error, "uq_vendors_organization_normalized_name") or (
                _has_vendor_constraint(error, "uq_vendors_organization_external_reference")
            ):
                raise VendorConflict from error
            raise
        await self._session.refresh(vendor)

        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.updated",
                resource_type="vendor",
                resource_id=vendor.id,
                event_metadata={"changed_fields": sorted(changes)},
            )
        )
        return vendor

    async def archive_vendor(
        self,
        principal: Principal,
        vendor_id: UUID,
    ) -> Vendor | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor archive requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._repository.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            return vendor

        vendor.archived_at = datetime.now(UTC)
        await self._session.flush()
        await self._session.refresh(vendor)
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.archived",
                resource_type="vendor",
                resource_id=vendor.id,
            )
        )
        return vendor

    async def restore_vendor(
        self,
        principal: Principal,
        vendor_id: UUID,
    ) -> Vendor | None:
        if not self._session.in_transaction():
            raise RuntimeError("vendor restore requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._repository.get_by_id_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is None:
            return vendor

        vendor.archived_at = None
        await self._session.flush()
        await self._session.refresh(vendor)
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.restored",
                resource_type="vendor",
                resource_id=vendor.id,
            )
        )
        return vendor

    async def get_vendor(self, principal: Principal, vendor_id: UUID) -> Vendor | None:
        organization_id = self._organization_id(principal)
        return await self._repository.get_by_id(organization_id, vendor_id)

    async def list_vendors(
        self,
        principal: Principal,
        *,
        query: str | None,
        include_archived: bool,
        limit: int,
        cursor: str | None,
    ) -> VendorPage:
        organization_id = self._organization_id(principal)
        if limit < 1:
            raise ValueError("limit must be positive")

        normalized_query = query.strip() if query is not None else None
        if not normalized_query:
            normalized_query = None
        items, next_cursor = await self._repository.list_for_organization(
            organization_id,
            limit=limit,
            cursor=cursor,
            query=normalized_query,
            include_archived=include_archived,
        )
        return VendorPage(items=items, next_cursor=next_cursor)

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if (
            principal.organization_id is None
            or not principal.membership_active
            or principal.membership_role is None
        ):
            raise VendorOrganizationMissing("an active organization membership is required")
        return principal.organization_id


def _has_vendor_constraint(error: BaseException, expected_name: str) -> bool:
    current_error: BaseException | None = error
    while current_error is not None:
        if getattr(current_error, "constraint_name", None) == expected_name:
            return True
        diagnostic = getattr(current_error, "diag", None)
        if getattr(diagnostic, "constraint_name", None) == expected_name:
            return True
        current_error = current_error.__cause__ or current_error.__context__
    return False
