from uuid import uuid4

import pytest

from app.core.policy import Action, Principal, can
from app.models.organizations import MembershipRole


@pytest.mark.parametrize(
    ("role", "allowed_actions"),
    [
        (
            MembershipRole.ADMIN,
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
                Action.VENDORS_ARCHIVE,
                Action.REQUIREMENTS_VIEW,
                Action.REQUIREMENTS_MANAGE,
                Action.ASSIGNMENTS_MANAGE,
                Action.ASSIGNMENTS_REVISION_APPLY,
                Action.DOCUMENTS_VIEW,
                Action.DOCUMENTS_ARCHIVE,
                Action.DOCUMENTS_UPLOAD,
            },
        ),
        (
            MembershipRole.COMPLIANCE_OFFICER,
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
            },
        ),
        (
            MembershipRole.READ_ONLY,
            {
                Action.ORG_READ,
                Action.MEMBERS_VIEW,
                Action.AUDIT_READ,
                Action.VENDORS_VIEW,
                Action.REQUIREMENTS_VIEW,
                Action.DOCUMENTS_VIEW,
            },
        ),
    ],
)
def test_policy_matches_role_action_matrix(
    role: MembershipRole, allowed_actions: set[Action]
) -> None:
    principal = Principal(
        user_id=uuid4(),
        is_platform_staff=False,
        membership_role=role,
        membership_active=True,
    )

    for action in Action:
        if action is Action.PLATFORM_ORG_CREATE or (
            action in {Action.ARCHIVE, Action.VENDORS_ARCHIVE, Action.DOCUMENTS_ARCHIVE}
            and role is MembershipRole.COMPLIANCE_OFFICER
        ):
            assert not can(principal, action)
        else:
            assert can(principal, action) is (action in allowed_actions)


def test_compliance_officer_can_archive_only_when_granted() -> None:
    principal = Principal(
        user_id=uuid4(),
        is_platform_staff=False,
        membership_role=MembershipRole.COMPLIANCE_OFFICER,
        membership_active=True,
        can_archive=True,
    )

    assert can(principal, Action.ARCHIVE)
    assert can(principal, Action.VENDORS_ARCHIVE)
    assert can(principal, Action.DOCUMENTS_ARCHIVE)
    assert not can(principal, Action.MEMBERS_MANAGE)


def test_inactive_or_missing_membership_denies_tenant_actions() -> None:
    principals = (
        Principal(
            user_id=uuid4(),
            is_platform_staff=False,
            membership_role=MembershipRole.ADMIN,
            membership_active=False,
        ),
        Principal(user_id=uuid4(), is_platform_staff=False),
    )

    for principal in principals:
        assert not can(principal, Action.ORG_READ)
        assert not can(principal, Action.AUDIT_READ)
        assert not can(principal, Action.ARCHIVE)
        assert not can(principal, Action.VENDORS_VIEW)
        assert not can(principal, Action.REQUIREMENTS_VIEW)
        assert not can(principal, Action.ASSIGNMENTS_MANAGE)
        assert not can(principal, Action.DOCUMENTS_VIEW)
        assert not can(principal, Action.DOCUMENTS_ARCHIVE)


def test_platform_staff_action_is_independent_of_tenant_membership() -> None:
    platform_staff = Principal(user_id=uuid4(), is_platform_staff=True)
    ordinary_user = Principal(user_id=uuid4(), is_platform_staff=False)

    assert can(platform_staff, Action.PLATFORM_ORG_CREATE)
    assert not can(ordinary_user, Action.PLATFORM_ORG_CREATE)


def test_platform_staff_still_needs_active_membership_for_tenant_actions() -> None:
    principal = Principal(user_id=uuid4(), is_platform_staff=True)

    assert not can(principal, Action.AUDIT_READ)
