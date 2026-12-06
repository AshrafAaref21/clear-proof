from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.models.audit import AuditEvent
from app.models.organizations import IdempotencyKey
from app.models.vendor_requirement_assignments import VendorRequirementAssignment
from app.repositories.assignments import AssignmentRepository
from app.services.idempotency import IdempotencyService


class AssignmentOrganizationMissing(ValueError):
    pass


class AssignmentVendorArchived(ValueError):
    pass


class AssignmentRequirementNotFound(ValueError):
    pass


class AssignmentRequirementInactive(ValueError):
    pass


class AssignmentInactive(ValueError):
    pass


@dataclass(frozen=True)
class AssignmentSet:
    items: list[VendorRequirementAssignment]


class AssignmentService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = AssignmentRepository(session)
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

    async def assign_requirements(
        self,
        principal: Principal,
        vendor_id: UUID,
        *,
        requirement_ids: list[UUID],
    ) -> AssignmentSet | None:
        if not self._session.in_transaction():
            raise RuntimeError("assignment requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._repository.get_vendor_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise AssignmentVendorArchived

        requirements_by_id = await self._repository.get_requirements(
            organization_id, requirement_ids
        )
        if len(requirements_by_id) != len(requirement_ids):
            raise AssignmentRequirementNotFound
        requirements = [requirements_by_id[requirement_id] for requirement_id in requirement_ids]
        if any(not requirement.is_active for requirement in requirements):
            raise AssignmentRequirementInactive
        if any(requirement.current_revision is None for requirement in requirements):
            raise RuntimeError("active requirement has no current revision")

        active_assignments = await self._repository.get_active_for_requirements(
            organization_id, vendor_id, requirement_ids
        )
        requirements_to_add = [
            requirement for requirement in requirements if requirement.id not in active_assignments
        ]
        created_assignments = await self._repository.create(
            organization_id, vendor_id, requirements_to_add
        )
        for assignment in created_assignments:
            self._session.add(
                AuditEvent(
                    organization_id=organization_id,
                    actor_type="user",
                    actor_id=principal.user_id,
                    action="vendor.requirement.assigned",
                    resource_type="vendor_requirement_assignment",
                    resource_id=assignment.id,
                    event_metadata={
                        "vendor_id": str(vendor_id),
                        "requirement_id": str(assignment.requirement_id),
                        "requirement_revision_id": str(assignment.requirement_revision_id),
                    },
                )
            )

        assignments = await self._repository.list_active_for_vendor(organization_id, vendor_id)
        return AssignmentSet(items=assignments)

    async def unassign_requirement(
        self,
        principal: Principal,
        vendor_id: UUID,
        assignment_id: UUID,
    ) -> VendorRequirementAssignment | None:
        if not self._session.in_transaction():
            raise RuntimeError("unassignment requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        assignment = await self._repository.get_for_update(
            organization_id,
            vendor_id,
            assignment_id,
        )
        if assignment is None:
            return None
        if assignment.deactivated_at is not None:
            return assignment

        assignment.deactivated_at = datetime.now(UTC)
        assignment.deactivated_by_user_id = principal.user_id
        await self._session.flush()
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="vendor.requirement.unassigned",
                resource_type="vendor_requirement_assignment",
                resource_id=assignment.id,
                event_metadata={
                    "vendor_id": str(vendor_id),
                    "requirement_id": str(assignment.requirement_id),
                    "requirement_revision_id": str(assignment.requirement_revision_id),
                },
            )
        )
        return assignment

    async def apply_latest_revision(
        self,
        principal: Principal,
        vendor_id: UUID,
        assignment_id: UUID,
    ) -> VendorRequirementAssignment | None:
        if not self._session.in_transaction():
            raise RuntimeError("revision application requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        vendor = await self._repository.get_vendor_for_update(organization_id, vendor_id)
        if vendor is None:
            return None
        if vendor.archived_at is not None:
            raise AssignmentVendorArchived

        assignment = await self._repository.get_for_update(
            organization_id,
            vendor_id,
            assignment_id,
        )
        if assignment is None:
            return None
        if assignment.deactivated_at is not None:
            raise AssignmentInactive

        requirements = await self._repository.get_requirements(
            organization_id, [assignment.requirement_id]
        )
        requirement = requirements.get(assignment.requirement_id)
        if requirement is None or requirement.current_revision is None:
            raise RuntimeError("assignment requirement has no current revision")

        latest_revision = requirement.current_revision
        previous_revision_id = assignment.requirement_revision_id
        if previous_revision_id != latest_revision.id:
            assignment.requirement_revision_id = latest_revision.id
            await self._session.flush()
            self._session.add(
                AuditEvent(
                    organization_id=organization_id,
                    actor_type="user",
                    actor_id=principal.user_id,
                    action="vendor.requirement.revision_applied",
                    resource_type="vendor_requirement_assignment",
                    resource_id=assignment.id,
                    event_metadata={
                        "vendor_id": str(vendor_id),
                        "requirement_id": str(assignment.requirement_id),
                        "previous_revision_id": str(previous_revision_id),
                        "applied_revision_id": str(latest_revision.id),
                        "applied_revision_number": latest_revision.revision_number,
                    },
                )
            )

        return await self._repository.get_with_revision(
            organization_id,
            vendor_id,
            assignment_id,
        )

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if (
            principal.organization_id is None
            or not principal.membership_active
            or principal.membership_role is None
        ):
            raise AssignmentOrganizationMissing("an active organization membership is required")
        return principal.organization_id
