from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.db.session import set_user_context, tenant_session


async def test_tenant_rls_and_provisioning_role_are_scoped(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
    provisioner_engine: AsyncEngine,
) -> None:
    user_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, user_id in enumerate(user_ids):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :id, :email, 'test-hash', 'Test', :last_name,
                        'test', :normalized_last_name
                    )
                    """),
                {
                    "id": user_id,
                    "email": f"member{index}@example.test",
                    "last_name": str(index),
                    "normalized_last_name": str(index),
                },
            )

    organization_ids: list[UUID] = []
    for index, user_id in enumerate(user_ids):
        async with provisioner_engine.begin() as connection:
            organization_id = await connection.scalar(text("SELECT gen_random_uuid()"))
            await connection.execute(
                text("SELECT set_config('app.org_id', :organization_id, true)"),
                {"organization_id": str(organization_id)},
            )
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Organization {index}",
                    "domain": f"org{index}.example.test",
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO memberships (organization_id, user_id, role) "
                    "VALUES (:organization_id, :user_id, 'admin')"
                ),
                {"organization_id": organization_id, "user_id": user_id},
            )
            organization_ids.append(organization_id)

    for index, (organization_id, user_id) in enumerate(
        zip(organization_ids, user_ids, strict=True)
    ):
        async with tenant_session(async_session_factory, organization_id) as session:
            await session.execute(
                text("""
                    INSERT INTO invitations (
                        organization_id, email, token_hash, invited_by_user_id, expires_at
                    ) VALUES (
                        :organization_id, :email, :token_hash, :user_id,
                        now() + interval '7 days'
                    )
                    """),
                {
                    "organization_id": organization_id,
                    "email": f"invite{index}@example.test",
                    "token_hash": uuid4().hex,
                    "user_id": user_id,
                },
            )
            await session.execute(
                text("""
                    INSERT INTO audit_events (
                        organization_id, actor_type, actor_id, action,
                        resource_type, resource_id
                    ) VALUES (
                        :organization_id, 'user', :user_id, 'test.created',
                        'organization', :organization_id
                    )
                    """),
                {"organization_id": organization_id, "user_id": user_id},
            )

    async with async_engine.connect() as connection:
        role = await connection.execute(
            text("""
                SELECT current_user, rolsuper, rolbypassrls
                FROM pg_roles WHERE rolname = current_user
                """)
        )
        role_name, is_superuser, bypasses_rls = role.one()
        assert role_name == "clearproof_app"
        assert not is_superuser
        assert not bypasses_rls

        table_count_queries = (
            text("SELECT count(*) FROM organizations"),
            text("SELECT count(*) FROM memberships"),
            text("SELECT count(*) FROM invitations"),
            text("SELECT count(*) FROM audit_events"),
        )
        for count_query in table_count_queries:
            visible_rows = await connection.scalar(count_query)
            assert visible_rows == 0

    async with provisioner_engine.connect() as connection:
        role = await connection.execute(
            text("""
                SELECT current_user, rolsuper, rolbypassrls
                FROM pg_roles WHERE rolname = current_user
                """)
        )
        role_name, is_superuser, bypasses_rls = role.one()
        assert role_name == "clearproof_provisioner"
        assert not is_superuser
        assert not bypasses_rls
        assert await connection.scalar(text("SELECT count(*) FROM organizations")) == 0

    organization_a, organization_b = organization_ids
    async with tenant_session(async_session_factory, organization_a) as session:
        for count_query in table_count_queries:
            visible_rows = await session.scalar(count_query)
            assert visible_rows == 1

        cross_tenant_update = await session.execute(
            text(
                "UPDATE invitations SET email = 'changed@example.test' "
                "WHERE organization_id = :organization_id"
            ),
            {"organization_id": organization_b},
        )
        assert cross_tenant_update.rowcount == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO invitations (
                        organization_id, email, token_hash, invited_by_user_id, expires_at
                    ) VALUES (
                        :organization_id, 'cross-tenant@example.test', :token_hash,
                        :user_id, now() + interval '7 days'
                    )
                    """),
                {
                    "organization_id": organization_b,
                    "token_hash": uuid4().hex,
                    "user_id": user_ids[0],
                },
            )

    async with provisioner_engine.begin() as connection:
        await connection.execute(
            text("SELECT set_config('app.org_id', :organization_id, true)"),
            {"organization_id": str(organization_a)},
        )
        visible_organizations = await connection.scalar(text("SELECT count(*) FROM organizations"))
        assert visible_organizations == 1

    for statement in (
        "UPDATE audit_events SET action = 'tampered'",
        "DELETE FROM audit_events",
    ):
        with pytest.raises(DBAPIError, match="audit_events are append-only"):
            async with migration_engine.begin() as connection:
                await connection.execute(text(statement))


async def test_user_context_can_only_read_own_membership_and_not_write_tenant_rows(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    user_ids = (uuid4(), uuid4())
    organization_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, (user_id, organization_id) in enumerate(
            zip(user_ids, organization_ids, strict=True)
        ):
            await connection.execute(
                text("""
                    INSERT INTO users (
                        id, email, password_hash, first_name, last_name,
                        first_name_normalized, last_name_normalized
                    ) VALUES (
                        :user_id, :email, 'test-hash', 'Test', 'User', 'test', 'user'
                    )
                    """),
                {"user_id": user_id, "email": f"self{index}@example.test"},
            )
            await connection.execute(
                text(
                    "INSERT INTO organizations (id, name, domain) "
                    "VALUES (:organization_id, :name, :domain)"
                ),
                {
                    "organization_id": organization_id,
                    "name": f"Self organization {index}",
                    "domain": f"self{index}.example.test",
                },
            )
            await connection.execute(
                text(
                    "INSERT INTO memberships (organization_id, user_id, role) "
                    "VALUES (:organization_id, :user_id, 'admin')"
                ),
                {"organization_id": organization_id, "user_id": user_id},
            )
            await connection.execute(
                text("""
                    INSERT INTO invitations (
                        organization_id, email, token_hash, invited_by_user_id, expires_at
                    ) VALUES (
                        :organization_id, :email, :token_hash, :user_id,
                        now() + interval '7 days'
                    )
                    """),
                {
                    "organization_id": organization_id,
                    "email": f"invite{index}@example.test",
                    "token_hash": uuid4().hex,
                    "user_id": user_id,
                },
            )

    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM memberships")) == 0

    async with async_session_factory() as session, session.begin():
        await set_user_context(session, user_ids[0])
        visible_memberships = await session.execute(text("SELECT user_id FROM memberships"))
        assert visible_memberships.scalars().all() == [user_ids[0]]
        assert await session.scalar(text("SELECT count(*) FROM organizations")) == 0
        assert await session.scalar(text("SELECT count(*) FROM invitations")) == 0
        update_result = await session.execute(
            text("UPDATE memberships SET can_archive = true WHERE user_id = :user_id"),
            {"user_id": user_ids[0]},
        )
        assert update_result.rowcount == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with async_session_factory() as session, session.begin():
            await set_user_context(session, user_ids[0])
            await session.execute(
                text(
                    "INSERT INTO memberships (organization_id, user_id, role) "
                    "VALUES (:organization_id, :user_id, 'admin')"
                ),
                {"organization_id": organization_ids[0], "user_id": user_ids[1]},
            )
