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


async def test_vendors_rls_is_scoped_and_fails_closed(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, organization_id in enumerate(organization_ids):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Vendor RLS organization {index}",
                    "domain": f"vendor-rls-{index}.example.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO vendors (organization_id, name, normalized_name)
                    VALUES (:organization_id, :name, :normalized_name)
                    """),
                {
                    "organization_id": organization_id,
                    "name": f"Vendor {index}",
                    "normalized_name": f"vendor {index}",
                },
            )

    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM vendors")) == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with async_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO vendors (organization_id, name, normalized_name)
                    VALUES (:organization_id, 'No context', 'no context')
                    """),
                {"organization_id": organization_ids[0]},
            )

    organization_a, organization_b = organization_ids
    async with tenant_session(async_session_factory, organization_a) as session:
        visible_organizations = await session.execute(
            text("SELECT organization_id FROM vendors ORDER BY organization_id")
        )
        assert visible_organizations.scalars().all() == [organization_a]

        cross_tenant_update = await session.execute(
            text("UPDATE vendors SET notes = 'cross-tenant' WHERE organization_id = :org_id"),
            {"org_id": organization_b},
        )
        assert cross_tenant_update.rowcount == 0

        await session.execute(
            text("""
                INSERT INTO vendors (organization_id, name, normalized_name)
                VALUES (:organization_id, 'Tenant A addition', 'tenant a addition')
                """),
            {"organization_id": organization_a},
        )

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO vendors (organization_id, name, normalized_name)
                    VALUES (:organization_id, 'Cross tenant', 'cross tenant')
                    """),
                {"organization_id": organization_b},
            )


async def test_vendor_contacts_rls_and_composite_vendor_fk(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_ids = (uuid4(), uuid4())
    vendor_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, (organization_id, vendor_id) in enumerate(
            zip(organization_ids, vendor_ids, strict=True)
        ):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Vendor contact RLS org {index}",
                    "domain": f"vendor-contact-rls-{index}.example.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO vendors (id, organization_id, name, normalized_name)
                    VALUES (:id, :organization_id, :name, :normalized_name)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": f"Contact vendor {index}",
                    "normalized_name": f"contact vendor {index}",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name, email
                    ) VALUES (
                        :organization_id, :vendor_id, 'First', 'Last', :email
                    )
                    """),
                {
                    "organization_id": organization_id,
                    "vendor_id": vendor_id,
                    "email": f"contact{index}@example.test",
                },
            )

    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM vendor_contacts")) == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with async_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name, email
                    ) VALUES (:organization_id, :vendor_id, 'No', 'Context', 'none@example.test')
                    """),
                {"organization_id": organization_ids[0], "vendor_id": vendor_ids[0]},
            )

    organization_a, organization_b = organization_ids
    vendor_a, vendor_b = vendor_ids
    async with tenant_session(async_session_factory, organization_a) as session:
        visible_contacts = await session.execute(text("SELECT vendor_id FROM vendor_contacts"))
        assert visible_contacts.scalars().all() == [vendor_a]

        cross_tenant_update = await session.execute(
            text("UPDATE vendor_contacts SET phone = '555' WHERE organization_id = :org_id"),
            {"org_id": organization_b},
        )
        assert cross_tenant_update.rowcount == 0

        await session.execute(
            text("""
                INSERT INTO vendor_contacts (
                    organization_id, vendor_id, first_name, last_name, phone
                ) VALUES (:organization_id, :vendor_id, 'Tenant', 'A', '555-0100')
                """),
            {"organization_id": organization_a, "vendor_id": vendor_a},
        )

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name, email
                    ) VALUES (:organization_id, :vendor_id, 'Cross', 'Tenant', 'cross@example.test')
                    """),
                {"organization_id": organization_b, "vendor_id": vendor_b},
            )

    with pytest.raises(DBAPIError, match="fk_vendor_contacts_organization_vendor"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name, email
                    ) VALUES (:organization_id, :vendor_id, 'Wrong', 'Vendor', 'wrong@example.test')
                    """),
                {"organization_id": organization_a, "vendor_id": vendor_b},
            )


async def test_vendor_contact_reachability_and_primary_constraints(
    migration_engine: AsyncEngine,
) -> None:
    organization_id = uuid4()
    vendor_id = uuid4()
    primary_contact_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
            {
                "id": organization_id,
                "name": "Vendor contact constraints org",
                "domain": "vendor-contact-constraints.example.test",
            },
        )
        await connection.execute(
            text("""
                INSERT INTO vendors (id, organization_id, name, normalized_name)
                VALUES (:id, :organization_id, 'Primary vendor', 'primary vendor')
                """),
            {"id": vendor_id, "organization_id": organization_id},
        )
        await connection.execute(
            text("""
                INSERT INTO vendor_contacts (
                    id, organization_id, vendor_id, first_name, last_name, email, is_primary
                ) VALUES (
                    :id, :organization_id, :vendor_id, 'Primary', 'Contact',
                    'primary@example.test', true
                )
                """),
            {
                "id": primary_contact_id,
                "organization_id": organization_id,
                "vendor_id": vendor_id,
            },
        )

    with pytest.raises(DBAPIError, match="ck_vendor_contacts_reachability"):
        async with migration_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name
                    ) VALUES (:organization_id, :vendor_id, 'No', 'Reachability')
                    """),
                {"organization_id": organization_id, "vendor_id": vendor_id},
            )

    with pytest.raises(DBAPIError, match="uq_vendor_contacts_one_active_primary"):
        async with migration_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO vendor_contacts (
                        organization_id, vendor_id, first_name, last_name, phone, is_primary
                    ) VALUES (:organization_id, :vendor_id, 'Second', 'Primary', '555', true)
                    """),
                {"organization_id": organization_id, "vendor_id": vendor_id},
            )

    async with migration_engine.begin() as connection:
        await connection.execute(
            text("UPDATE vendor_contacts SET deactivated_at = now() WHERE id = :id"),
            {"id": primary_contact_id},
        )
        await connection.execute(
            text("""
                INSERT INTO vendor_contacts (
                    organization_id, vendor_id, first_name, last_name, phone, is_primary
                ) VALUES (:organization_id, :vendor_id, 'Next', 'Primary', '555', true)
                """),
            {"organization_id": organization_id, "vendor_id": vendor_id},
        )


async def test_requirements_rls_revision_creation_and_immutability(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_ids = (uuid4(), uuid4())
    requirement_ids = (uuid4(), uuid4())
    revision_ids = (uuid4(), uuid4())
    async with migration_engine.begin() as connection:
        for index, (organization_id, requirement_id, revision_id) in enumerate(
            zip(organization_ids, requirement_ids, revision_ids, strict=True)
        ):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Requirement RLS org {index}",
                    "domain": f"requirement-rls-{index}.example.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO requirements (
                        id, organization_id, normalized_name, current_revision_number
                    ) VALUES (:id, :organization_id, :normalized_name, 1)
                    """),
                {
                    "id": requirement_id,
                    "organization_id": organization_id,
                    "normalized_name": f"requirement {index}",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO requirement_revisions (
                        id, organization_id, requirement_id, revision_number,
                        name, description, document_type
                    ) VALUES (
                        :id, :organization_id, :requirement_id, 1,
                        :name, 'Provide current evidence', 'certificate_of_insurance'
                    )
                    """),
                {
                    "id": revision_id,
                    "organization_id": organization_id,
                    "requirement_id": requirement_id,
                    "name": f"Requirement {index}",
                },
            )

    async with async_engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM requirements")) == 0
        assert await connection.scalar(text("SELECT count(*) FROM requirement_revisions")) == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with async_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO requirements (organization_id, normalized_name)
                    VALUES (:organization_id, 'No context')
                    """),
                {"organization_id": organization_ids[0]},
            )

    organization_a, organization_b = organization_ids
    async with tenant_session(async_session_factory, organization_a) as session:
        assert await session.scalar(text("SELECT count(*) FROM requirements")) == 1
        assert await session.scalar(text("SELECT count(*) FROM requirement_revisions")) == 1

        cross_requirement_update = await session.execute(
            text("UPDATE requirements SET is_active = false WHERE organization_id = :org_id"),
            {"org_id": organization_b},
        )
        assert cross_requirement_update.rowcount == 0
        assert await session.scalar(text("SELECT count(*) FROM requirement_revisions")) == 1

        new_requirement_id = uuid4()
        new_revision_id = uuid4()
        await session.execute(
            text("""
                INSERT INTO requirements (
                    id, organization_id, normalized_name, current_revision_number
                ) VALUES (:id, :organization_id, 'new requirement', 1)
                """),
            {"id": new_requirement_id, "organization_id": organization_a},
        )
        await session.execute(
            text("""
                INSERT INTO requirement_revisions (
                    id, organization_id, requirement_id, revision_number,
                    name, description, document_type
                ) VALUES (
                    :id, :organization_id, :requirement_id, 1,
                    'New requirement', 'Provide current evidence', 'other'
                )
                """),
            {
                "id": new_revision_id,
                "organization_id": organization_a,
                "requirement_id": new_requirement_id,
            },
        )

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO requirements (organization_id, normalized_name)
                    VALUES (:organization_id, 'Cross-tenant requirement')
                    """),
                {"organization_id": organization_b},
            )

    with pytest.raises(DBAPIError, match="fk_requirement_revisions_organization_requirement"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO requirement_revisions (
                        organization_id, requirement_id, revision_number,
                        name, description, document_type
                    ) VALUES (
                        :organization_id, :requirement_id, 2,
                        'Cross reference', 'Provide current evidence', 'other'
                    )
                    """),
                {
                    "organization_id": organization_a,
                    "requirement_id": requirement_ids[1],
                },
            )

    for statement in (
        "UPDATE requirement_revisions SET name = 'changed' WHERE id = :id",
        "DELETE FROM requirement_revisions WHERE id = :id",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            async with tenant_session(async_session_factory, organization_a) as session:
                await session.execute(text(statement), {"id": revision_ids[0]})


async def test_requirement_current_revision_fk_rejects_missing_revision(
    migration_engine: AsyncEngine,
) -> None:
    organization_id = uuid4()
    requirement_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
            {
                "id": organization_id,
                "name": "Missing revision org",
                "domain": "missing-revision.example.test",
            },
        )

    with pytest.raises(DBAPIError, match="fk_requirements_current_revision"):
        async with migration_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO requirements (
                        id, organization_id, normalized_name, current_revision_number
                    ) VALUES (:id, :organization_id, 'missing revision', 2)
                    """),
                {"id": requirement_id, "organization_id": organization_id},
            )
            await connection.execute(
                text("""
                    INSERT INTO requirement_revisions (
                        organization_id, requirement_id, revision_number,
                        name, description, document_type
                    ) VALUES (
                        :organization_id, :requirement_id, 1,
                        'Missing revision', 'Provide current evidence', 'other'
                    )
                    """),
                {"organization_id": organization_id, "requirement_id": requirement_id},
            )


async def test_vendor_requirement_assignments_rls_and_soft_deactivation(
    async_engine: AsyncEngine,
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_ids = (uuid4(), uuid4())
    vendor_ids = (uuid4(), uuid4())
    requirement_ids = (uuid4(), uuid4())
    revision_ids = (uuid4(), uuid4())
    assignment_ids = (uuid4(), uuid4())
    actor_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO users (
                    id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized
                ) VALUES (
                    :id, 'assignment-actor@example.test', 'test-hash',
                    'Assignment', 'Actor', 'assignment', 'actor'
                )
                """),
            {"id": actor_id},
        )
        for index, (
            organization_id,
            vendor_id,
            requirement_id,
            revision_id,
            assignment_id,
        ) in enumerate(
            zip(
                organization_ids,
                vendor_ids,
                requirement_ids,
                revision_ids,
                assignment_ids,
                strict=True,
            )
        ):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Assignment RLS org {index}",
                    "domain": f"assignment-rls-{index}.example.test",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO vendors (id, organization_id, name, normalized_name)
                    VALUES (:id, :organization_id, :name, :normalized_name)
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_id,
                    "name": f"Assignment vendor {index}",
                    "normalized_name": f"assignment vendor {index}",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO requirements (
                        id, organization_id, normalized_name, current_revision_number
                    ) VALUES (:id, :organization_id, :normalized_name, 1)
                    """),
                {
                    "id": requirement_id,
                    "organization_id": organization_id,
                    "normalized_name": f"assignment requirement {index}",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO requirement_revisions (
                        id, organization_id, requirement_id, revision_number,
                        name, description, document_type
                    ) VALUES (
                        :id, :organization_id, :requirement_id, 1,
                        :name, 'Provide current evidence', 'other'
                    )
                    """),
                {
                    "id": revision_id,
                    "organization_id": organization_id,
                    "requirement_id": requirement_id,
                    "name": f"Assignment requirement {index}",
                },
            )
            await connection.execute(
                text("""
                    INSERT INTO vendor_requirement_assignments (
                        id, organization_id, vendor_id, requirement_id, requirement_revision_id
                    ) VALUES (
                        :id, :organization_id, :vendor_id, :requirement_id, :revision_id
                    )
                    """),
                {
                    "id": assignment_id,
                    "organization_id": organization_id,
                    "vendor_id": vendor_id,
                    "requirement_id": requirement_id,
                    "revision_id": revision_id,
                },
            )

    async with async_engine.connect() as connection:
        assignment_count = await connection.scalar(
            text("SELECT count(*) FROM vendor_requirement_assignments")
        )
        assert assignment_count == 0

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with async_engine.begin() as connection:
            await connection.execute(
                text("""
                    INSERT INTO vendor_requirement_assignments (
                        organization_id, vendor_id, requirement_id, requirement_revision_id
                    ) VALUES (:organization_id, :vendor_id, :requirement_id, :revision_id)
                    """),
                {
                    "organization_id": organization_ids[0],
                    "vendor_id": vendor_ids[0],
                    "requirement_id": requirement_ids[0],
                    "revision_id": revision_ids[0],
                },
            )

    organization_a, organization_b = organization_ids
    async with tenant_session(async_session_factory, organization_a) as session:
        visible_ids = await session.execute(text("SELECT id FROM vendor_requirement_assignments"))
        assert visible_ids.scalars().all() == [assignment_ids[0]]

        cross_tenant_update = await session.execute(
            text("""
                UPDATE vendor_requirement_assignments
                SET deactivated_at = now(), deactivated_by_user_id = :actor_id
                WHERE organization_id = :organization_id
                """),
            {"organization_id": organization_b, "actor_id": actor_id},
        )
        assert cross_tenant_update.rowcount == 0

        await session.execute(
            text("""
                UPDATE vendor_requirement_assignments
                SET deactivated_at = now(), deactivated_by_user_id = :actor_id
                WHERE id = :assignment_id
                """),
            {"actor_id": actor_id, "assignment_id": assignment_ids[0]},
        )
        await session.execute(
            text("""
                INSERT INTO vendor_requirement_assignments (
                    organization_id, vendor_id, requirement_id, requirement_revision_id
                ) VALUES (:organization_id, :vendor_id, :requirement_id, :revision_id)
                """),
            {
                "organization_id": organization_a,
                "vendor_id": vendor_ids[0],
                "requirement_id": requirement_ids[0],
                "revision_id": revision_ids[0],
            },
        )
        retained = await session.execute(
            text("""
                SELECT deactivated_at, deactivated_by_user_id
                FROM vendor_requirement_assignments WHERE id = :id
                """),
            {"id": assignment_ids[0]},
        )
        deactivated_at, deactivated_by_user_id = retained.one()
        assert deactivated_at is not None
        assert deactivated_by_user_id == actor_id
        active_assignment_count = await session.scalar(
            text("""
                SELECT count(*) FROM vendor_requirement_assignments
                WHERE deactivated_at IS NULL
            """)
        )
        assert active_assignment_count == 1

    with pytest.raises(DBAPIError, match="uq_vendor_requirement_assignments_active"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO vendor_requirement_assignments (
                        organization_id, vendor_id, requirement_id, requirement_revision_id
                    ) VALUES (:organization_id, :vendor_id, :requirement_id, :revision_id)
                    """),
                {
                    "organization_id": organization_a,
                    "vendor_id": vendor_ids[0],
                    "requirement_id": requirement_ids[0],
                    "revision_id": revision_ids[0],
                },
            )

    with pytest.raises(DBAPIError, match="row-level security policy"):
        async with tenant_session(async_session_factory, organization_a) as session:
            await session.execute(
                text("""
                    INSERT INTO vendor_requirement_assignments (
                        organization_id, vendor_id, requirement_id, requirement_revision_id
                    ) VALUES (:organization_id, :vendor_id, :requirement_id, :revision_id)
                    """),
                {
                    "organization_id": organization_b,
                    "vendor_id": vendor_ids[1],
                    "requirement_id": requirement_ids[1],
                    "revision_id": revision_ids[1],
                },
            )

    with pytest.raises(DBAPIError, match="fk_vendor_requirement_assignments_requirement_revision"):
        async with tenant_session(async_session_factory, organization_a) as session:
            mismatched_vendor_id = uuid4()
            await session.execute(
                text("""
                    INSERT INTO vendors (id, organization_id, name, normalized_name)
                    VALUES (
                        :id, :organization_id, 'Mismatched revision vendor',
                        'mismatched revision vendor'
                    )
                    """),
                {"id": mismatched_vendor_id, "organization_id": organization_a},
            )
            await session.execute(
                text("""
                    INSERT INTO vendor_requirement_assignments (
                        organization_id, vendor_id, requirement_id, requirement_revision_id
                    ) VALUES (:organization_id, :vendor_id, :requirement_id, :revision_id)
                    """),
                {
                    "organization_id": organization_a,
                    "vendor_id": mismatched_vendor_id,
                    "requirement_id": requirement_ids[0],
                    "revision_id": revision_ids[1],
                },
            )
