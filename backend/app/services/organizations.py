import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import Principal
from app.db.session import set_tenant_context
from app.models.audit import AuditEvent
from app.models.identity import User
from app.models.organizations import (
    IdempotencyKey,
    Invitation,
    Membership,
    MembershipRole,
    Organization,
)
from app.repositories.organizations import OrganizationRepository
from app.services.security_events import record_security_event


@dataclass(frozen=True)
class OrganizationMember:
    user_id: UUID
    email: str
    first_name: str
    last_name: str
    role: MembershipRole
    is_active: bool
    can_archive: bool


@dataclass(frozen=True)
class OrganizationMemberPage:
    items: list[OrganizationMember]
    next_cursor: str | None


@dataclass(frozen=True)
class IssuedInvitation:
    invitation: Invitation
    token: str


INVITATION_LIFETIME = timedelta(days=7)


class OrganizationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = OrganizationRepository(session)

    async def create_organization(
        self,
        principal: Principal,
        *,
        name: str,
        domain: str,
        first_admin_email: str,
    ) -> Organization:
        if not self._session.in_transaction():
            raise RuntimeError(
                "organization creation requires a caller-owned transaction"
            )
        if not principal.is_platform_staff:
            raise PermissionError("platform staff role required")

        normalized_name = name.strip()
        normalized_domain = domain.strip().casefold()
        normalized_admin_email = first_admin_email.strip().casefold()
        if not normalized_name:
            raise ValueError("organization name must not be empty")
        if not normalized_domain:
            raise ValueError("organization domain must not be empty")

        first_admin = await self._session.scalar(
            select(User).where(User.email == normalized_admin_email)
        )
        if first_admin is None:
            raise FirstAdminNotFound

        existing_membership = await self._session.scalar(
            select(Membership).where(Membership.user_id == first_admin.id)
        )
        if existing_membership is not None:
            raise FirstAdminAlreadyAssigned

        organization = Organization(
            id=uuid4(),
            name=normalized_name,
            domain=normalized_domain,
        )
        try:
            async with self._session.begin_nested():
                await set_tenant_context(self._session, organization.id)
                self._session.add(organization)
                await self._session.flush()
                self._session.add(
                    Membership(
                        organization_id=organization.id,
                        user_id=first_admin.id,
                        role=MembershipRole.ADMIN,
                        is_active=True,
                        can_archive=True,
                    )
                )
                await self._session.flush()
        except IntegrityError as error:
            if error.orig is not None:
                if _has_constraint_name(error.orig, "uq_organizations_name"):
                    raise OrganizationNameConflict from error
                if _has_constraint_name(error.orig, "uq_organizations_domain"):
                    raise OrganizationDomainConflict from error
                if _has_constraint_name(error.orig, "uq_memberships_user_id"):
                    raise FirstAdminAlreadyAssigned from error
            raise

        await record_security_event(
            self._session,
            action="organization.created",
            actor_type="user",
            actor_id=principal.user_id,
            resource_type="organization",
            resource_id=organization.id,
            metadata={
                "name": organization.name,
                "domain": organization.domain,
                "first_admin_email": normalized_admin_email,
            },
        )
        return organization

    async def issue_invitation(
        self,
        principal: Principal,
        *,
        email: str,
    ) -> IssuedInvitation:
        if not self._session.in_transaction():
            raise RuntimeError("invitation issue requires a caller-owned transaction")
        if principal.organization_id is None:
            raise InvitationOrganizationMissing

        normalized_email = email.strip().casefold()
        if not normalized_email:
            raise ValueError("invitation email must not be empty")

        existing_membership = await self._session.scalar(
            select(Membership)
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.organization_id == principal.organization_id,
                User.email == normalized_email,
            )
        )
        if existing_membership is not None:
            raise InvitedUserAlreadyMember

        existing_pending = await self._session.scalar(
            select(Invitation).where(
                Invitation.organization_id == principal.organization_id,
                Invitation.email == normalized_email,
                Invitation.accepted_at.is_(None),
                Invitation.cancelled_at.is_(None),
            )
        )
        if existing_pending is not None:
            raise PendingInvitationConflict

        token = secrets.token_urlsafe(32)
        invitation = Invitation(
            organization_id=principal.organization_id,
            email=normalized_email,
            token_hash=hashlib.sha256(token.encode("ascii")).hexdigest(),
            invited_by_user_id=principal.user_id,
            expires_at=datetime.now(UTC) + INVITATION_LIFETIME,
        )
        self._session.add(invitation)
        await self._session.flush()
        self._session.add(
            AuditEvent(
                organization_id=principal.organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="invitation.issued",
                resource_type="invitation",
                resource_id=invitation.id,
                event_metadata={
                    "email": normalized_email,
                    "expires_at": invitation.expires_at.isoformat(),
                },
            )
        )
        return IssuedInvitation(invitation=invitation, token=token)

    async def resend_invitation(
        self, principal: Principal, *, invitation_id: UUID
    ) -> IssuedInvitation | None:
        if not self._session.in_transaction():
            raise RuntimeError("invitation resend requires a caller-owned transaction")
        if principal.organization_id is None:
            return None
        invitation = await self._session.scalar(
            select(Invitation)
            .where(
                Invitation.id == invitation_id,
                Invitation.organization_id == principal.organization_id,
            )
            .with_for_update()
        )
        if invitation is None:
            return None
        if invitation.accepted_at is not None or invitation.cancelled_at is not None:
            raise InvitationNotPending
        token = secrets.token_urlsafe(32)
        invitation.token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        invitation.expires_at = datetime.now(UTC) + INVITATION_LIFETIME
        self._session.add(
            AuditEvent(
                organization_id=principal.organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="invitation.resent",
                resource_type="invitation",
                resource_id=invitation.id,
                event_metadata={"email": invitation.email},
            )
        )
        await self._session.flush()
        return IssuedInvitation(invitation=invitation, token=token)

    async def cancel_invitation(
        self,
        principal: Principal,
        *,
        invitation_id: UUID,
    ) -> Invitation | None:
        if not self._session.in_transaction():
            raise RuntimeError("invitation cancel requires a caller-owned transaction")
        if principal.organization_id is None:
            return None

        invitation = await self._session.scalar(
            select(Invitation)
            .where(
                Invitation.id == invitation_id,
                Invitation.organization_id == principal.organization_id,
            )
            .with_for_update()
        )
        if invitation is None:
            return None
        if invitation.accepted_at is not None or invitation.cancelled_at is not None:
            raise InvitationNotPending

        now = datetime.now(UTC)
        invitation.cancelled_at = now
        self._session.add(
            AuditEvent(
                organization_id=principal.organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="invitation.cancelled",
                resource_type="invitation",
                resource_id=invitation.id,
                event_metadata={"email": invitation.email},
            )
        )
        return invitation

    async def accept_invitation(
        self,
        principal: Principal,
        *,
        token: str,
    ) -> UUID | None:
        if not self._session.in_transaction():
            raise RuntimeError(
                "invitation acceptance requires a caller-owned transaction"
            )
        if not token:
            return None

        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        invitation = await self._session.scalar(
            select(Invitation).where(Invitation.token_hash == token_hash)
        )
        if invitation is None:
            return None

        user = await self._session.scalar(
            select(User).where(User.id == principal.user_id).with_for_update()
        )
        if user is None or user.email != invitation.email:
            raise InvitationEmailMismatch

        now = datetime.now(UTC)
        if invitation.accepted_at is not None:
            raise InvitationAlreadyAccepted
        if invitation.cancelled_at is not None:
            raise InvitationCancelled
        if invitation.expires_at <= now:
            raise InvitationExpired

        existing_membership = await self._session.scalar(
            select(Membership).where(Membership.user_id == user.id)
        )
        if existing_membership is not None:
            raise InvitedUserAlreadyMember

        await set_tenant_context(self._session, invitation.organization_id)
        invitation = await self._session.scalar(
            select(Invitation)
            .where(Invitation.id == invitation.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if invitation is None or invitation.token_hash != token_hash:
            return None
        if invitation.accepted_at is not None:
            raise InvitationAlreadyAccepted
        if invitation.cancelled_at is not None:
            raise InvitationCancelled
        if invitation.expires_at <= datetime.now(UTC):
            raise InvitationExpired

        membership = Membership(
            organization_id=invitation.organization_id,
            user_id=user.id,
            role=MembershipRole.READ_ONLY,
            is_active=True,
            can_archive=False,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(membership)
                await self._session.flush()
                invitation.accepted_at = now
                await self._session.flush()
        except IntegrityError as error:
            if error.orig is not None and _has_constraint_name(
                error.orig, "uq_memberships_user_id"
            ):
                raise InvitedUserAlreadyMember from error
            raise

        self._session.add(
            AuditEvent(
                organization_id=invitation.organization_id,
                actor_type="user",
                actor_id=user.id,
                action="invitation.accepted",
                resource_type="invitation",
                resource_id=invitation.id,
                event_metadata={"email": invitation.email},
            )
        )
        return invitation.organization_id

    async def get_current_organization(
        self, principal: Principal
    ) -> Organization | None:
        if principal.organization_id is None:
            return None

        return await self._repository.get_by_id(principal.organization_id)

    async def list_current_organization_members(
        self, principal: Principal, *, limit: int, cursor: str | None
    ) -> OrganizationMemberPage | None:
        if principal.organization_id is None:
            return None

        rows, next_cursor = await self._repository.list_members(
            principal.organization_id,
            limit=limit,
            cursor=cursor,
        )
        return OrganizationMemberPage(
            items=[
                OrganizationMember(
                    user_id=user.id,
                    email=user.email,
                    first_name=user.first_name,
                    last_name=user.last_name,
                    role=membership.role,
                    is_active=membership.is_active,
                    can_archive=membership.can_archive,
                )
                for user, membership in rows
            ],
            next_cursor=next_cursor,
        )

    async def get_idempotency_replay(
        self,
        *,
        principal: Principal,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
    ) -> IdempotencyKey | None:
        if principal.organization_id is None:
            return None
        request_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        row = await self._session.scalar(
            select(IdempotencyKey)
            .where(
                IdempotencyKey.organization_id == principal.organization_id,
                IdempotencyKey.key == idempotency_key,
                IdempotencyKey.action == action,
            )
            .with_for_update()
        )
        if row is None:
            return None
        if row.expires_at <= datetime.now(UTC):
            await self._session.delete(row)
            await self._session.flush()
            return None
        if row.request_hash != request_hash:
            raise IdempotencyKeyConflict
        return row

    async def store_idempotency_response(
        self,
        *,
        principal: Principal,
        action: str,
        idempotency_key: str,
        payload: dict[str, object],
        status_code: int,
        response_body: dict[str, object],
    ) -> None:
        if principal.organization_id is None:
            raise InvitationOrganizationMissing
        request_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self._session.add(
            IdempotencyKey(
                organization_id=principal.organization_id,
                key=idempotency_key,
                action=action,
                request_hash=request_hash,
                status_code=status_code,
                response_body=response_body,
                expires_at=datetime.now(UTC) + timedelta(hours=24),
            )
        )

    async def update_membership(
        self,
        principal: Principal,
        *,
        user_id: UUID,
        role: MembershipRole,
        is_active: bool,
        can_archive: bool,
    ) -> OrganizationMember | None:
        if not self._session.in_transaction():
            raise RuntimeError("membership update requires a caller-owned transaction")
        if principal.organization_id is None:
            return None

        organization = await self._repository.get_by_id_for_update(
            principal.organization_id
        )
        if organization is None:
            return None

        membership = await self._session.scalar(
            select(Membership)
            .where(
                Membership.organization_id == principal.organization_id,
                Membership.user_id == user_id,
            )
            .with_for_update()
        )
        if membership is None:
            return None

        if (
            membership.role is MembershipRole.ADMIN
            and membership.is_active
            and (role is not MembershipRole.ADMIN or not is_active)
        ):
            active_admin_count = await self._session.scalar(
                select(func.count())
                .select_from(Membership)
                .where(
                    Membership.organization_id == principal.organization_id,
                    Membership.role == MembershipRole.ADMIN,
                    Membership.is_active.is_(True),
                )
            )
            if active_admin_count == 1:
                raise LastActiveAdminConflict

        old_values = {
            "role": membership.role.value,
            "is_active": membership.is_active,
            "can_archive": membership.can_archive,
        }
        membership.role = role
        membership.is_active = is_active
        membership.can_archive = can_archive
        await self._session.flush()

        user = await self._session.scalar(select(User).where(User.id == user_id))
        if user is None:
            return None

        self._session.add(
            AuditEvent(
                organization_id=principal.organization_id,
                actor_type="user",
                actor_id=principal.user_id,
                action="membership.updated",
                resource_type="membership",
                resource_id=membership.id,
                event_metadata={
                    "before": old_values,
                    "after": {
                        "role": role.value,
                        "is_active": is_active,
                        "can_archive": can_archive,
                    },
                },
            )
        )
        return OrganizationMember(
            user_id=user.id,
            email=user.email,
            first_name=user.first_name,
            last_name=user.last_name,
            role=membership.role,
            is_active=membership.is_active,
            can_archive=membership.can_archive,
        )

    async def update_current_organization_name(
        self, principal: Principal, name: str
    ) -> Organization | None:
        if not self._session.in_transaction():
            raise RuntimeError(
                "organization update requires a caller-owned transaction"
            )
        if principal.organization_id is None:
            return None

        normalized_name = name.strip()
        if not normalized_name:
            raise ValueError("organization name must not be empty")

        organization = await self._repository.get_by_id_for_update(
            principal.organization_id
        )
        if organization is None or organization.name == normalized_name:
            return organization

        old_name = organization.name
        try:
            async with self._session.begin_nested():
                organization.name = normalized_name
                await self._session.flush()
        except IntegrityError as error:
            if error.orig is not None and _has_constraint_name(
                error.orig, "uq_organizations_name"
            ):
                raise OrganizationNameConflict from error
            raise

        await self._session.refresh(organization)
        self._session.add(
            AuditEvent(
                organization_id=organization.id,
                actor_type="user",
                actor_id=principal.user_id,
                action="organization.name_changed",
                resource_type="organization",
                resource_id=organization.id,
                event_metadata={"old_name": old_name, "new_name": normalized_name},
            )
        )
        return organization


class OrganizationNameConflict(ValueError):
    pass


class OrganizationDomainConflict(ValueError):
    pass


class FirstAdminNotFound(ValueError):
    pass


class FirstAdminAlreadyAssigned(ValueError):
    pass


class PendingInvitationConflict(ValueError):
    pass


class InvitedUserAlreadyMember(ValueError):
    pass


class InvitationNotPending(ValueError):
    pass


class InvitationEmailMismatch(ValueError):
    pass


class InvitationAlreadyAccepted(ValueError):
    pass


class InvitationCancelled(ValueError):
    pass


class InvitationExpired(ValueError):
    pass


class InvitationOrganizationMissing(ValueError):
    pass


class LastActiveAdminConflict(ValueError):
    pass


class IdempotencyKeyConflict(ValueError):
    pass


def _has_constraint_name(error: BaseException, expected_name: str) -> bool:
    current_error: BaseException | None = error
    while current_error is not None:
        if getattr(current_error, "constraint_name", None) == expected_name:
            return True
        diagnostic = getattr(current_error, "diag", None)
        if getattr(diagnostic, "constraint_name", None) == expected_name:
            return True
        current_error = current_error.__cause__ or current_error.__context__
    return False
