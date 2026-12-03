import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from starlette.types import ASGIApp

from app.core.config import get_settings
from app.core.policy import Principal
from app.core.tokens import create_access_token
from app.db.session import set_tenant_context, set_user_context
from app.main import create_app
from app.models.organizations import Invitation, MembershipRole
from app.services.organizations import OrganizationService

_JWT_KEY = "organization-test-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def organization_client(
    async_session_factory: async_sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[ASGIApp, AsyncClient]]:
    monkeypatch.setenv("JWT_SIGNING_KEY", _JWT_KEY)
    get_settings.cache_clear()
    app = create_app()
    app.state.session_factory = async_session_factory
    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client
    finally:
        get_settings.cache_clear()


async def test_org_me_returns_the_caller_organization_for_all_active_roles(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    members = [
        (uuid4(), uuid4(), MembershipRole.ADMIN),
        (uuid4(), uuid4(), MembershipRole.COMPLIANCE_OFFICER),
        (uuid4(), uuid4(), MembershipRole.READ_ONLY),
    ]

    async with migration_engine.begin() as connection:
        for index, (user_id, organization_id, role) in enumerate(members):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :user_id, :email, 'test-hash', 'Test', 'Member', 'test', 'member'
                    )
                    """),
                {"user_id": user_id, "email": f"member{index}@example.com"},
            )
            await connection.execute(
                text(
                    "INSERT INTO organizations (id, name, domain) "
                    "VALUES (:organization_id, :name, :domain)"
                ),
                {
                    "organization_id": organization_id,
                    "name": f"Organization {index}",
                    "domain": f"org{index}.example.com",
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO memberships (organization_id, user_id, role) "
                    "VALUES (:organization_id, :user_id, :role)"
                ),
                {
                    "organization_id": organization_id,
                    "user_id": user_id,
                    "role": role.value,
                },
            )

    for user_id, organization_id, _role in members:
        token = create_access_token(user_id, 0)
        response = await client.get(
            f"/api/v1/orgs/me?organization_id={uuid4()}",
            headers={"Authorization": f"Bearer {token}"},
        )

        assert response.status_code == 200
        assert response.json()["id"] == str(organization_id)
        assert response.json()["name"].startswith("Organization ")


@pytest.mark.parametrize("membership_state", ["missing", "inactive"])
async def test_org_me_denies_missing_or_inactive_membership(
    membership_state: str,
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'no-org@example.com', 'test-hash', 'No', 'Org', 'no', 'org'
                )
                """),
            {"user_id": user_id},
        )
        if membership_state == "inactive":
            organization_id = uuid4()
            await connection.execute(
                text(
                    "INSERT INTO organizations (id, name, domain) "
                    "VALUES (:organization_id, 'Inactive Org', 'inactive.example.com')"
                ),
                {"organization_id": organization_id},
            )
            await connection.execute(
                text(
                    "INSERT INTO memberships "
                    "(organization_id, user_id, role, is_active) "
                    "VALUES (:organization_id, :user_id, 'admin', false)"
                ),
                {"organization_id": organization_id, "user_id": user_id},
            )

    token = create_access_token(user_id, 0)
    response = await client.get("/api/v1/orgs/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 403
    assert response.json()["type"] == "urn:clearproof:problem:forbidden"


async def test_admin_can_update_organization_name_and_audit_it(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id, organization_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'admin-update@example.com', 'test-hash',
                    'Admin', 'Update', 'admin', 'update'
                )
                """),
            {"user_id": user_id},
        )
        await connection.execute(
            text(
                "INSERT INTO organizations (id, name, domain) "
                "VALUES (:organization_id, 'Before Name', 'stable.example.com')"
            ),
            {"organization_id": organization_id},
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role) "
                "VALUES (:organization_id, :user_id, 'admin')"
            ),
            {"organization_id": organization_id, "user_id": user_id},
        )

    token = create_access_token(user_id, 0)
    response = await client.patch(
        "/api/v1/orgs/me",
        json={"name": "  After Name  "},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert response.json()["name"] == "After Name"
    assert response.json()["domain"] == "stable.example.com"
    async with migration_engine.connect() as connection:
        event = (
            await connection.execute(
                text(
                    "SELECT actor_id, action, metadata FROM audit_events "
                    "WHERE organization_id = :organization_id"
                ),
                {"organization_id": organization_id},
            )
        ).one()
    assert event.actor_id == user_id
    assert event.action == "organization.name_changed"
    assert event.metadata == {"old_name": "Before Name", "new_name": "After Name"}


@pytest.mark.parametrize("role", ["compliance_officer", "read_only"])
async def test_non_admin_cannot_update_organization_name(
    role: str,
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id, organization_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, :email, 'test-hash', 'Member', 'User', 'member', 'user'
                )
                """),
            {"user_id": user_id, "email": f"{user_id.hex}@example.com"},
        )
        await connection.execute(
            text(
                "INSERT INTO organizations (id, name, domain) "
                "VALUES (:organization_id, 'Unchanged Org', :domain)"
            ),
            {
                "organization_id": organization_id,
                "domain": f"{user_id.hex}.example.com",
            },
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role) "
                "VALUES (:organization_id, :user_id, :role)"
            ),
            {"organization_id": organization_id, "user_id": user_id, "role": role},
        )

    token = create_access_token(user_id, 0)
    response = await client.patch(
        "/api/v1/orgs/me",
        json={"name": "Attempted Change"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 403
    async with migration_engine.connect() as connection:
        name = await connection.scalar(
            text("SELECT name FROM organizations WHERE id = :organization_id"),
            {"organization_id": organization_id},
        )
    assert name == "Unchanged Org"


async def test_organization_name_conflict_returns_409_without_audit_event(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id, organization_id, other_organization_id = uuid4(), uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'conflict@example.com', 'test-hash',
                    'Name', 'Conflict', 'name', 'conflict'
                )
                """),
            {"user_id": user_id},
        )
        await connection.execute(
            text(
                "INSERT INTO organizations (id, name, domain) "
                "VALUES (:id, 'Current Name', 'current.example.com'), "
                "(:other_id, 'Taken Name', 'taken.example.com')"
            ),
            {"id": organization_id, "other_id": other_organization_id},
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role) "
                "VALUES (:organization_id, :user_id, 'admin')"
            ),
            {"organization_id": organization_id, "user_id": user_id},
        )

    token = create_access_token(user_id, 0)
    response = await client.patch(
        "/api/v1/orgs/me",
        json={"name": "Taken Name"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 409
    async with migration_engine.connect() as connection:
        current_name = await connection.scalar(
            text("SELECT name FROM organizations WHERE id = :organization_id"),
            {"organization_id": organization_id},
        )
        audit_count = await connection.scalar(
            text("SELECT count(*) FROM audit_events WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )
    assert current_name == "Current Name"
    assert audit_count == 0


async def test_organization_domain_is_not_mutable(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id, organization_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'immutable-domain@example.com', 'test-hash',
                    'Immutable', 'Domain', 'immutable', 'domain'
                )
                """),
            {"user_id": user_id},
        )
        await connection.execute(
            text(
                "INSERT INTO organizations (id, name, domain) "
                "VALUES (:organization_id, 'Immutable Domain', 'immutable.example.com')"
            ),
            {"organization_id": organization_id},
        )
        await connection.execute(
            text(
                "INSERT INTO memberships (organization_id, user_id, role) "
                "VALUES (:organization_id, :user_id, 'admin')"
            ),
            {"organization_id": organization_id, "user_id": user_id},
        )

    token = create_access_token(user_id, 0)
    response = await client.patch(
        "/api/v1/orgs/me",
        json={"name": "Valid Name", "domain": "other.example.com"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"


async def test_platform_staff_can_create_organization_and_assign_first_admin(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    staff_id, admin_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized, is_platform_staff
                ) VALUES (
                    :staff_id, 'staff@example.com', 'test-hash', 'Platform', 'Staff',
                    'platform', 'staff', true
                ), (
                    :admin_id, 'first.admin@example.com', 'test-hash', 'First', 'Admin',
                    'first', 'admin', false
                )
                """),
            {"staff_id": staff_id, "admin_id": admin_id},
        )

    token = create_access_token(staff_id, 0)
    response = await client.post(
        "/api/v1/orgs",
        json={
            "name": "Provisioned Organization",
            "domain": "provisioned.example.com",
            "first_admin_email": "first.admin@example.com",
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 201
    organization_id = response.json()["id"]
    async with migration_engine.connect() as connection:
        membership = (
            await connection.execute(
                text("""
                    SELECT organization_id, user_id, role, is_active, can_archive
                    FROM memberships
                    WHERE organization_id = :organization_id
                """),
                {"organization_id": organization_id},
            )
        ).one()
        event = await connection.scalar(
            text("""
                SELECT count(*) FROM security_events
                WHERE action = 'organization.created'
                AND actor_id = :staff_id
            """),
            {"staff_id": staff_id},
        )

    assert str(membership.organization_id) == organization_id
    assert membership.user_id == admin_id
    assert membership.role == "admin"
    assert membership.is_active is True
    assert membership.can_archive is True
    assert event == 1


async def test_ordinary_user_cannot_create_organization(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    user_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :user_id, 'ordinary@example.com', 'test-hash',
                    'Ordinary', 'User', 'ordinary', 'user'
                )
                """),
            {"user_id": user_id},
        )

    token = create_access_token(user_id, 0)
    response = await client.post(
        "/api/v1/orgs",
        json={
            "name": "Forbidden Organization",
            "domain": "forbidden.example.com",
            "first_admin_email": "ordinary@example.com",
        },
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 403
    assert response.json()["type"] == "urn:clearproof:problem:forbidden"


async def test_admin_can_issue_and_account_can_accept_invitation(
    organization_client: tuple[ASGIApp, AsyncClient],
    async_session_factory: async_sessionmaker,
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    admin_id, recipient_id, organization_id = uuid4(), uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :admin_id, 'inviting.admin@example.com', 'test-hash',
                    'Inviting', 'Admin', 'inviting', 'admin'
                ), (
                    :recipient_id, 'invited.user@example.com', 'test-hash',
                    'Invited', 'User', 'invited', 'user'
                )
                """),
            {"admin_id": admin_id, "recipient_id": recipient_id},
        )
        await connection.execute(
            text("""
                INSERT INTO organizations (id, name, domain)
                VALUES (:organization_id, 'Inviting Org', 'inviting.example.com')
                """),
            {"organization_id": organization_id},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin')
                """),
            {"organization_id": organization_id, "admin_id": admin_id},
        )

    async with async_session_factory() as session, session.begin():
        await set_tenant_context(session, organization_id)
        issued = await OrganizationService(session).issue_invitation(
            Principal(
                user_id=admin_id,
                is_platform_staff=False,
                organization_id=organization_id,
                membership_role=MembershipRole.ADMIN,
                membership_active=True,
            ),
            email="invited.user@example.com",
        )

    assert issued.invitation.expires_at > datetime.now(UTC)
    token_hash = hashlib.sha256(issued.token.encode("ascii")).hexdigest()

    async with async_session_factory() as session, session.begin():
        await set_user_context(session, recipient_id)
        visible_invitation = await session.scalar(
            select(Invitation).where(Invitation.token_hash == token_hash)
        )
    assert visible_invitation is not None

    recipient_token = create_access_token(recipient_id, 0)
    accepted = await client.post(
        "/api/v1/invitations/accept",
        json={"token": issued.token},
        headers={
            "Authorization": f"Bearer {recipient_token}",
            "Idempotency-Key": "accept-invite-1",
        },
    )

    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["organization_id"] == str(organization_id)
    async with migration_engine.connect() as connection:
        stored_hash = await connection.scalar(
            text("SELECT token_hash FROM invitations WHERE id = :invitation_id"),
            {"invitation_id": issued.invitation.id},
        )
        membership_role = await connection.scalar(
            text("""
                SELECT role FROM memberships
                WHERE organization_id = :organization_id
                AND user_id = :recipient_id
            """),
            {"organization_id": organization_id, "recipient_id": recipient_id},
        )

    assert stored_hash == token_hash
    assert issued.token != stored_hash
    assert membership_role == "read_only"


async def test_last_active_admin_cannot_be_demoted_or_deactivated(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    admin_id, organization_id = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :admin_id, 'last.admin@example.com', 'test-hash',
                    'Last', 'Admin', 'last', 'admin'
                )
                """),
            {"admin_id": admin_id},
        )
        await connection.execute(
            text("""
                INSERT INTO organizations (id, name, domain)
                VALUES (:organization_id, 'Last Admin Org', 'last-admin.example.com')
                """),
            {"organization_id": organization_id},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin')
                """),
            {"organization_id": organization_id, "admin_id": admin_id},
        )

    token = create_access_token(admin_id, 0)
    response = await client.patch(
        f"/api/v1/orgs/me/members/{admin_id}",
        json={"role": "read_only", "is_active": False, "can_archive": False},
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "last-admin-1",
        },
    )

    assert response.status_code == 409
    assert response.json()["type"] == "urn:clearproof:problem:last-active-admin"


async def test_member_update_idempotency_conflict_for_different_payload(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    admin_id, member_id, organization_id = uuid4(), uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :admin_id, 'idem.admin@example.com', 'test-hash',
                    'Idem', 'Admin', 'idem', 'admin'
                ), (
                    :member_id, 'idem.member@example.com', 'test-hash',
                    'Idem', 'Member', 'idem', 'member'
                )
                """),
            {"admin_id": admin_id, "member_id": member_id},
        )
        await connection.execute(
            text("""
                INSERT INTO organizations (id, name, domain)
                VALUES (:organization_id, 'Idem Org', 'idem.example.com')
                """),
            {"organization_id": organization_id},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:organization_id, :admin_id, 'admin'),
                       (:organization_id, :member_id, 'read_only')
                """),
            {
                "organization_id": organization_id,
                "admin_id": admin_id,
                "member_id": member_id,
            },
        )

    token = create_access_token(admin_id, 0)
    first = await client.patch(
        f"/api/v1/orgs/me/members/{member_id}",
        json={"role": "compliance_officer", "is_active": True, "can_archive": False},
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "member-update-1",
        },
    )
    assert first.status_code == 200

    conflict = await client.patch(
        f"/api/v1/orgs/me/members/{member_id}",
        json={"role": "read_only", "is_active": True, "can_archive": False},
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "member-update-1",
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["type"] == "urn:clearproof:problem:idempotency-key-conflict"


async def test_cross_organization_member_id_returns_404(
    organization_client: tuple[ASGIApp, AsyncClient],
    migration_engine: AsyncEngine,
) -> None:
    _app, client = organization_client
    admin_id, member_id, org_a_id, org_b_id = uuid4(), uuid4(), uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :admin_id, 'org-a-admin@example.com', 'test-hash',
                    'OrgA', 'Admin', 'orga', 'admin'
                ), (
                    :member_id, 'org-b-member@example.com', 'test-hash',
                    'OrgB', 'Member', 'orgb', 'member'
                )
                """),
            {"admin_id": admin_id, "member_id": member_id},
        )
        await connection.execute(
            text("""
                INSERT INTO organizations (id, name, domain)
                VALUES (:org_a_id, 'Org A', 'org-a.example.com'),
                       (:org_b_id, 'Org B', 'org-b.example.com')
                """),
            {"org_a_id": org_a_id, "org_b_id": org_b_id},
        )
        await connection.execute(
            text("""
                INSERT INTO memberships (organization_id, user_id, role)
                VALUES (:org_a_id, :admin_id, 'admin'),
                       (:org_b_id, :member_id, 'read_only')
                """),
            {
                "org_a_id": org_a_id,
                "org_b_id": org_b_id,
                "admin_id": admin_id,
                "member_id": member_id,
            },
        )

    token = create_access_token(admin_id, 0)
    response = await client.patch(
        f"/api/v1/orgs/me/members/{member_id}",
        json={"role": "compliance_officer", "is_active": True, "can_archive": False},
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "cross-org-member-1",
        },
    )

    assert response.status_code == 404
    assert response.json()["type"] == "urn:clearproof:problem:membership-not-found"
