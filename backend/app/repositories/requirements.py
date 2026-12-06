from uuid import UUID, uuid4

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.requirements import (
    Requirement,
    RequirementDocumentType,
    RequirementRevision,
)


class RequirementRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_with_first_revision(
        self,
        organization_id: UUID,
        *,
        name: str,
        normalized_name: str,
        description: str,
        document_type: RequirementDocumentType,
        is_active: bool,
    ) -> tuple[Requirement, RequirementRevision] | None:
        requirement_id = await self._session.scalar(
            insert(Requirement)
            .values(
                id=uuid4(),
                organization_id=organization_id,
                normalized_name=normalized_name,
                current_revision_number=1,
                is_active=is_active,
            )
            .on_conflict_do_nothing(constraint="uq_requirements_org_normalized_name")
            .returning(Requirement.id)
        )
        if requirement_id is None:
            return None

        requirement = await self._session.scalar(
            select(Requirement).where(
                Requirement.organization_id == organization_id,
                Requirement.id == requirement_id,
            )
        )
        if requirement is None:
            raise RuntimeError("created requirement could not be loaded")

        revision = RequirementRevision(
            id=uuid4(),
            organization_id=organization_id,
            requirement_id=requirement_id,
            revision_number=1,
            name=name,
            description=description,
            document_type=document_type,
        )
        self._session.add(revision)
        await self._session.flush()
        await self._session.refresh(requirement)
        return requirement, revision

    async def get_by_id_for_update(
        self, organization_id: UUID, requirement_id: UUID
    ) -> Requirement | None:
        return await self._session.scalar(
            select(Requirement)
            .where(
                Requirement.organization_id == organization_id,
                Requirement.id == requirement_id,
            )
            .with_for_update()
        )

    async def get_revision(
        self,
        organization_id: UUID,
        requirement_id: UUID,
        revision_number: int,
    ) -> RequirementRevision | None:
        return await self._session.scalar(
            select(RequirementRevision).where(
                RequirementRevision.organization_id == organization_id,
                RequirementRevision.requirement_id == requirement_id,
                RequirementRevision.revision_number == revision_number,
            )
        )

    async def list_for_organization(
        self,
        organization_id: UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[Requirement], str | None]:
        statement = (
            select(Requirement)
            .options(selectinload(Requirement.current_revision))
            .where(Requirement.organization_id == organization_id)
        )
        if cursor is not None:
            position = decode_cursor(cursor)
            if set(position) != {
                "organization_id",
                "normalized_name",
                "id",
            } or position["organization_id"] != str(organization_id):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                cursor_id = UUID(position["id"])
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            statement = statement.where(
                tuple_(Requirement.normalized_name, Requirement.id)
                > tuple_(position["normalized_name"], cursor_id)
            )

        statement = statement.order_by(Requirement.normalized_name, Requirement.id).limit(limit + 1)
        requirements = list((await self._session.scalars(statement)).all())
        has_more = len(requirements) > limit
        page = requirements[:limit]
        next_cursor = None
        if has_more and page:
            last_requirement = page[-1]
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "normalized_name": last_requirement.normalized_name,
                    "id": str(last_requirement.id),
                }
            )
        return page, next_cursor
