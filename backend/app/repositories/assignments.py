from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.requirements import Requirement
from app.models.vendor_requirement_assignments import VendorRequirementAssignment
from app.models.vendors import Vendor


class AssignmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_vendor_for_update(self, organization_id: UUID, vendor_id: UUID) -> Vendor | None:
        return await self._session.scalar(
            select(Vendor)
            .where(
                Vendor.organization_id == organization_id,
                Vendor.id == vendor_id,
            )
            .with_for_update()
        )

    async def get_requirements(
        self, organization_id: UUID, requirement_ids: list[UUID]
    ) -> dict[UUID, Requirement]:
        statement = (
            select(Requirement)
            .options(selectinload(Requirement.current_revision))
            .where(
                Requirement.organization_id == organization_id,
                Requirement.id.in_(requirement_ids),
            )
            .with_for_update()
        )
        requirements = (await self._session.scalars(statement)).all()
        return {requirement.id: requirement for requirement in requirements}

    async def get_active_for_requirements(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        requirement_ids: list[UUID],
    ) -> dict[UUID, VendorRequirementAssignment]:
        statement = select(VendorRequirementAssignment).where(
            VendorRequirementAssignment.organization_id == organization_id,
            VendorRequirementAssignment.vendor_id == vendor_id,
            VendorRequirementAssignment.requirement_id.in_(requirement_ids),
            VendorRequirementAssignment.deactivated_at.is_(None),
        )
        assignments = (await self._session.scalars(statement)).all()
        return {assignment.requirement_id: assignment for assignment in assignments}

    async def get_for_update(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        assignment_id: UUID,
    ) -> VendorRequirementAssignment | None:
        statement = (
            select(VendorRequirementAssignment)
            .where(
                VendorRequirementAssignment.organization_id == organization_id,
                VendorRequirementAssignment.vendor_id == vendor_id,
                VendorRequirementAssignment.id == assignment_id,
            )
            .with_for_update()
        )
        return await self._session.scalar(statement)

    async def get_with_revision(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        assignment_id: UUID,
    ) -> VendorRequirementAssignment | None:
        statement = (
            select(VendorRequirementAssignment)
            .options(selectinload(VendorRequirementAssignment.requirement_revision))
            .where(
                VendorRequirementAssignment.organization_id == organization_id,
                VendorRequirementAssignment.vendor_id == vendor_id,
                VendorRequirementAssignment.id == assignment_id,
            )
        )
        return await self._session.scalar(statement)

    async def create(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        requirements: list[Requirement],
    ) -> list[VendorRequirementAssignment]:
        assignments = [
            VendorRequirementAssignment(
                id=uuid4(),
                organization_id=organization_id,
                vendor_id=vendor_id,
                requirement_id=requirement.id,
                requirement_revision_id=requirement.current_revision.id,
            )
            for requirement in requirements
        ]
        self._session.add_all(assignments)
        await self._session.flush()
        return assignments

    async def list_active_for_vendor(
        self, organization_id: UUID, vendor_id: UUID
    ) -> list[VendorRequirementAssignment]:
        statement = (
            select(VendorRequirementAssignment)
            .options(selectinload(VendorRequirementAssignment.requirement_revision))
            .where(
                VendorRequirementAssignment.organization_id == organization_id,
                VendorRequirementAssignment.vendor_id == vendor_id,
                VendorRequirementAssignment.deactivated_at.is_(None),
            )
            .order_by(
                VendorRequirementAssignment.created_at,
                VendorRequirementAssignment.id,
            )
        )
        return list((await self._session.scalars(statement)).all())
