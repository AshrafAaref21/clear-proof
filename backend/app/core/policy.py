from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.models.organizations import MembershipRole


class Action(StrEnum):
    ORG_READ = "org.read"
    ORG_UPDATE = "org.update"
    MEMBERS_VIEW = "members.view"
    MEMBERS_MANAGE = "members.manage"
    INVITATIONS_MANAGE = "invitations.manage"
    ARCHIVE = "archive"
    AUDIT_READ = "audit.read"
    PLATFORM_ORG_CREATE = "platform.org.create"
    VENDORS_VIEW = "vendors.view"
    VENDORS_MANAGE = "vendors.manage"
    VENDORS_ARCHIVE = "vendors.archive"
    REQUIREMENTS_VIEW = "requirements.view"
    REQUIREMENTS_MANAGE = "requirements.manage"
    ASSIGNMENTS_MANAGE = "assignments.manage"
    ASSIGNMENTS_REVISION_APPLY = "assignments.revision.apply"
    DOCUMENTS_VIEW = "documents.view"
    DOCUMENTS_ARCHIVE = "documents.archive"
    DOCUMENTS_UPLOAD = "documents.upload"


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    is_platform_staff: bool
    organization_id: UUID | None = None
    membership_role: MembershipRole | None = None
    membership_active: bool = False
    can_archive: bool = False


_ROLE_ACTIONS: dict[MembershipRole, frozenset[Action]] = {
    MembershipRole.ADMIN: frozenset(
        {
            Action.ORG_READ,
            Action.ORG_UPDATE,
            Action.MEMBERS_VIEW,
            Action.MEMBERS_MANAGE,
            Action.INVITATIONS_MANAGE,
            Action.ARCHIVE,
            Action.AUDIT_READ,
            Action.VENDORS_VIEW,
            Action.VENDORS_MANAGE,
            Action.REQUIREMENTS_VIEW,
            Action.REQUIREMENTS_MANAGE,
            Action.ASSIGNMENTS_MANAGE,
            Action.ASSIGNMENTS_REVISION_APPLY,
            Action.DOCUMENTS_VIEW,
            Action.DOCUMENTS_ARCHIVE,
            Action.DOCUMENTS_UPLOAD,
        }
    ),
    MembershipRole.COMPLIANCE_OFFICER: frozenset(
        {
            Action.ORG_READ,
            Action.MEMBERS_VIEW,
            Action.AUDIT_READ,
            Action.VENDORS_VIEW,
            Action.VENDORS_MANAGE,
            Action.REQUIREMENTS_VIEW,
            Action.ASSIGNMENTS_MANAGE,
            Action.DOCUMENTS_VIEW,
            Action.DOCUMENTS_UPLOAD,
        }
    ),
    MembershipRole.READ_ONLY: frozenset(
        {
            Action.ORG_READ,
            Action.MEMBERS_VIEW,
            Action.AUDIT_READ,
            Action.VENDORS_VIEW,
            Action.REQUIREMENTS_VIEW,
            Action.DOCUMENTS_VIEW,
        }
    ),
}


def can(principal: Principal, action: Action) -> bool:
    if action is Action.PLATFORM_ORG_CREATE:
        return principal.is_platform_staff

    if not principal.membership_active or principal.membership_role is None:
        return False

    if action in {Action.ARCHIVE, Action.VENDORS_ARCHIVE, Action.DOCUMENTS_ARCHIVE}:
        return principal.membership_role is MembershipRole.ADMIN or (
            principal.membership_role is MembershipRole.COMPLIANCE_OFFICER and principal.can_archive
        )

    return action in _ROLE_ACTIONS[principal.membership_role]
