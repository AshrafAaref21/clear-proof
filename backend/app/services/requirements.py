from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.models.audit import AuditEvent
from app.models.organizations import IdempotencyKey
from app.models.requirements import (
    Requirement,
    RequirementDocumentType,
    RequirementRevision,
)
from app.repositories.requirements import RequirementRepository
from app.services.idempotency import IdempotencyService


class RequirementOrganizationMissing(ValueError):
    pass


class RequirementNameRequired(ValueError):
    pass


class RequirementDescriptionRequired(ValueError):
    pass


class RequirementUpdateInvalid(ValueError):
    pass


class RequirementConflict(ValueError):
    pass


@dataclass(frozen=True)
class RequirementPage:
    items: list[Requirement]
    next_cursor: str | None


@dataclass(frozen=True)
class CreatedRequirement:
    requirement: Requirement
    revision: RequirementRevision


@dataclass(frozen=True)
class UpdatedRequirement:
    requirement: Requirement
    revision: RequirementRevision


class RequirementService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = RequirementRepository(session)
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

    async def create_requirement(
        self,
        principal: Principal,
        *,
        name: str,
        description: str,
        document_type: RequirementDocumentType,
        is_active: bool,
    ) -> CreatedRequirement:
        if not self._session.in_transaction():
            raise RuntimeError("requirement creation requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        normalized_name = name.strip()
        normalized_description = description.strip()
        if not normalized_name:
            raise RequirementNameRequired
        if not normalized_description:
            raise RequirementDescriptionRequired

        created = await self._repository.create_with_first_revision(
            organization_id,
            name=normalized_name,
            normalized_name=normalized_name.casefold(),
            description=normalized_description,
            document_type=document_type,
            is_active=is_active,
        )
        if created is None:
            raise RequirementConflict
        requirement, revision = created
        self._session.add(
            AuditEvent(
                organization_id=organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="requirement.created",
                resource_type="requirement",
                resource_id=requirement.id,
                event_metadata={"revision_number": revision.revision_number},
            )
        )
        return CreatedRequirement(requirement=requirement, revision=revision)

    async def update_requirement(
        self,
        principal: Principal,
        requirement_id: UUID,
        *,
        changes: dict[str, object],
    ) -> UpdatedRequirement | None:
        if not self._session.in_transaction():
            raise RuntimeError("requirement update requires a caller-owned transaction")
        organization_id = self._organization_id(principal)
        requirement = await self._repository.get_by_id_for_update(organization_id, requirement_id)
        if requirement is None:
            return None

        allowed_fields = {"name", "description", "document_type", "is_active"}
        if not changes or not changes.keys() <= allowed_fields:
            raise RequirementUpdateInvalid

        revision = await self._repository.get_revision(
            organization_id, requirement_id, requirement.current_revision_number
        )
        if revision is None:
            raise RuntimeError("current requirement revision could not be loaded")

        name = revision.name
        description = revision.description
        document_type = revision.document_type
        if "name" in changes:
            raw_name = changes["name"]
            if not isinstance(raw_name, str) or not raw_name.strip():
                raise RequirementNameRequired
            name = raw_name.strip()
        if "description" in changes:
            raw_description = changes["description"]
            if not isinstance(raw_description, str) or not raw_description.strip():
                raise RequirementDescriptionRequired
            description = raw_description.strip()
        if "document_type" in changes:
            raw_document_type = changes["document_type"]
            if isinstance(raw_document_type, RequirementDocumentType):
                document_type = raw_document_type
            elif isinstance(raw_document_type, str):
                try:
                    document_type = RequirementDocumentType(raw_document_type)
                except ValueError as error:
                    raise RequirementUpdateInvalid from error
            else:
                raise RequirementUpdateInvalid

        is_active = requirement.is_active
        if "is_active" in changes:
            raw_is_active = changes["is_active"]
            if not isinstance(raw_is_active, bool):
                raise RequirementUpdateInvalid
            is_active = raw_is_active

        definition_changed = (
            name != revision.name
            or description != revision.description
            or document_type != revision.document_type
        )
        active_changed = is_active != requirement.is_active
        if definition_changed:
            next_revision = RequirementRevision(
                organization_id=organization_id,
                requirement_id=requirement.id,
                revision_number=requirement.current_revision_number + 1,
                name=name,
                description=description,
                document_type=document_type,
            )
            requirement.normalized_name = name.casefold()
            requirement.current_revision_number = next_revision.revision_number
            self._session.add(next_revision)
            revision = next_revision
        if active_changed:
            requirement.is_active = is_active

        if definition_changed or active_changed:
            try:
                await self._session.flush()
            except IntegrityError as error:
                if _has_requirement_constraint(error, "uq_requirements_org_normalized_name"):
                    raise RequirementConflict from error
                raise
            await self._session.refresh(requirement)

        if definition_changed:
            self._session.add(
                AuditEvent(
                    organization_id=organization_id,
                    actor_type="user",
                    actor_id=principal.user_id,
                    action="requirement.revised",
                    resource_type="requirement",
                    resource_id=requirement.id,
                    event_metadata={
                        "revision_number": revision.revision_number,
                    },
                )
            )
        if active_changed:
            self._session.add(
                AuditEvent(
                    organization_id=organization_id,
                    actor_type="user",
                    actor_id=principal.user_id,
                    action=("requirement.activated" if is_active else "requirement.deactivated"),
                    resource_type="requirement",
                    resource_id=requirement.id,
                )
            )
        return UpdatedRequirement(requirement=requirement, revision=revision)

    async def list_for_principal(
        self,
        principal: Principal,
        *,
        limit: int,
        cursor: str | None,
    ) -> RequirementPage:
        if limit < 1:
            raise ValueError("limit must be positive")
        organization_id = self._organization_id(principal)
        items, next_cursor = await self._repository.list_for_organization(
            organization_id,
            limit=limit,
            cursor=cursor,
        )
        return RequirementPage(items=items, next_cursor=next_cursor)

    @staticmethod
    def _organization_id(principal: Principal) -> UUID:
        if (
            principal.organization_id is None
            or not principal.membership_active
            or principal.membership_role is None
        ):
            raise RequirementOrganizationMissing("an active organization membership is required")
        return principal.organization_id


def _has_requirement_constraint(error: BaseException, expected_name: str) -> bool:
    current_error: BaseException | None = error
    while current_error is not None:
        if getattr(current_error, "constraint_name", None) == expected_name:
            return True
        diagnostic = getattr(current_error, "diag", None)
        if getattr(diagnostic, "constraint_name", None) == expected_name:
            return True
        current_error = current_error.__cause__ or current_error.__context__
    return False
