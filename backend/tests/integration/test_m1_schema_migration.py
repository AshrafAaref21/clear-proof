import asyncio
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


async def test_m1_schema_migration_creates_tables_and_constraints(
    async_engine: AsyncEngine,
) -> None:
    async with async_engine.connect() as connection:

        def get_schema(connection):
            inspector = inspect(connection)
            table_names = set(inspector.get_table_names())
            unique_constraints = {
                (table_name, constraint["name"])
                for table_name in (
                    "users",
                    "organizations",
                    "memberships",
                    "invitations",
                    "refresh_tokens",
                    "password_reset_tokens",
                    "idempotency_keys",
                    "vendors",
                    "vendor_contacts",
                )
                for constraint in inspector.get_unique_constraints(table_name)
            }
            check_constraints = {
                (table_name, constraint["name"])
                for table_name in (
                    "memberships",
                    "audit_events",
                    "vendors",
                    "vendor_contacts",
                )
                for constraint in inspector.get_check_constraints(table_name)
            }
            invitation_indexes = inspector.get_indexes("invitations")
            vendor_indexes = inspector.get_indexes("vendors")
            vendor_columns = {column["name"] for column in inspector.get_columns("vendors")}
            vendor_foreign_keys = inspector.get_foreign_keys("vendors")
            contact_indexes = inspector.get_indexes("vendor_contacts")
            contact_columns = {
                column["name"] for column in inspector.get_columns("vendor_contacts")
            }
            contact_foreign_keys = inspector.get_foreign_keys("vendor_contacts")
            return (
                table_names,
                unique_constraints,
                check_constraints,
                invitation_indexes,
                vendor_indexes,
                vendor_columns,
                vendor_foreign_keys,
                contact_indexes,
                contact_columns,
                contact_foreign_keys,
            )

        (
            table_names,
            unique_constraints,
            check_constraints,
            invitation_indexes,
            vendor_indexes,
            vendor_columns,
            vendor_foreign_keys,
            contact_indexes,
            contact_columns,
            contact_foreign_keys,
        ) = await connection.run_sync(get_schema)

    assert {
        "users",
        "organizations",
        "memberships",
        "invitations",
        "refresh_tokens",
        "password_reset_tokens",
        "audit_events",
        "vendors",
        "vendor_contacts",
    } <= table_names
    assert ("users", "uq_users_email") in unique_constraints
    assert ("organizations", "uq_organizations_name") in unique_constraints
    assert ("organizations", "uq_organizations_domain") in unique_constraints
    assert ("memberships", "uq_memberships_user_id") in unique_constraints
    assert ("memberships", "uq_memberships_org_user") in unique_constraints
    assert (
        "idempotency_keys",
        "uq_idempotency_keys_org_action_key",
    ) in unique_constraints
    assert ("invitations", "uq_invitations_token_hash") in unique_constraints
    assert ("vendors", "uq_vendors_organization_id_id") in unique_constraints
    assert ("vendors", "uq_vendors_organization_normalized_name") in unique_constraints
    assert ("memberships", "ck_memberships_role") in check_constraints
    assert ("audit_events", "ck_audit_events_actor_type") in check_constraints
    assert ("vendors", "ck_vendors_name_nonempty") in check_constraints
    assert ("vendors", "ck_vendors_normalized_name_nonempty") in check_constraints
    assert ("vendor_contacts", "ck_vendor_contacts_first_name") in check_constraints
    assert ("vendor_contacts", "ck_vendor_contacts_last_name") in check_constraints
    assert ("vendor_contacts", "ck_vendor_contacts_reachability") in check_constraints
    pending_invitation_index = next(
        index for index in invitation_indexes if index["name"] == "uq_invitations_org_email_pending"
    )
    assert pending_invitation_index["unique"]
    external_reference_index = next(
        index
        for index in vendor_indexes
        if index["name"] == "uq_vendors_organization_external_reference"
    )
    assert external_reference_index["unique"]
    assert vendor_columns == {
        "id",
        "organization_id",
        "name",
        "normalized_name",
        "legal_name",
        "website",
        "external_reference",
        "notes",
        "created_at",
        "updated_at",
        "archived_at",
    }
    assert any(
        foreign_key["constrained_columns"] == ["organization_id"]
        and foreign_key["referred_table"] == "organizations"
        for foreign_key in vendor_foreign_keys
    )
    assert contact_columns == {
        "id",
        "organization_id",
        "vendor_id",
        "first_name",
        "last_name",
        "email",
        "phone",
        "job_title",
        "is_primary",
        "created_at",
        "updated_at",
        "deactivated_at",
    }
    assert any(
        foreign_key["name"] == "fk_vendor_contacts_organization_vendor"
        and foreign_key["constrained_columns"] == ["organization_id", "vendor_id"]
        and foreign_key["referred_table"] == "vendors"
        and foreign_key["referred_columns"] == ["organization_id", "id"]
        for foreign_key in contact_foreign_keys
    )
    active_primary_index = next(
        index
        for index in contact_indexes
        if index["name"] == "uq_vendor_contacts_one_active_primary"
    )
    assert active_primary_index["unique"]

    async with async_engine.connect() as connection:
        rls_result = await connection.execute(
            text("""
                SELECT relrowsecurity, relforcerowsecurity
                FROM pg_class WHERE oid = 'vendors'::regclass
                """)
        )
        rls_enabled, rls_forced = rls_result.one()
        policy_exists = await connection.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'vendors')")
        )
        contact_rls_result = await connection.execute(
            text("""
                SELECT relrowsecurity, relforcerowsecurity
                FROM pg_class WHERE oid = 'vendor_contacts'::regclass
                """)
        )
        contact_rls_enabled, contact_rls_forced = contact_rls_result.one()
        contact_policy_exists = await connection.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'vendor_contacts')")
        )
    assert rls_enabled
    assert rls_forced
    assert policy_exists
    assert contact_rls_enabled
    assert contact_rls_forced
    assert contact_policy_exists


async def test_requirement_revision_schema_is_tenant_scoped(
    async_engine: AsyncEngine,
) -> None:
    async with async_engine.connect() as connection:

        def get_schema(connection):
            inspector = inspect(connection)
            requirements_columns = {
                column["name"] for column in inspector.get_columns("requirements")
            }
            revision_columns = {
                column["name"] for column in inspector.get_columns("requirement_revisions")
            }
            requirements_unique = {
                constraint["name"]
                for constraint in inspector.get_unique_constraints("requirements")
            }
            revision_unique = {
                constraint["name"]
                for constraint in inspector.get_unique_constraints("requirement_revisions")
            }
            requirements_foreign_keys = inspector.get_foreign_keys("requirements")
            revision_foreign_keys = inspector.get_foreign_keys("requirement_revisions")
            revision_checks = {
                constraint["name"]
                for constraint in inspector.get_check_constraints("requirement_revisions")
            }
            return (
                requirements_columns,
                revision_columns,
                requirements_unique,
                revision_unique,
                requirements_foreign_keys,
                revision_foreign_keys,
                revision_checks,
            )

        (
            requirements_columns,
            revision_columns,
            requirements_unique,
            revision_unique,
            requirements_foreign_keys,
            revision_foreign_keys,
            revision_checks,
        ) = await connection.run_sync(get_schema)

        rls_states = {}
        for table_name in ("requirements", "requirement_revisions"):
            result = await connection.execute(
                text("""
                    SELECT relrowsecurity, relforcerowsecurity
                    FROM pg_class WHERE oid = to_regclass(:table_name)
                    """),
                {"table_name": f"public.{table_name}"},
            )
            rls_states[table_name] = result.one()
        revision_update_granted = await connection.scalar(
            text("SELECT has_table_privilege(current_user, 'requirement_revisions', 'UPDATE')")
        )

    assert requirements_columns == {
        "id",
        "organization_id",
        "normalized_name",
        "current_revision_number",
        "is_active",
        "created_at",
        "updated_at",
    }
    assert revision_columns == {
        "id",
        "organization_id",
        "requirement_id",
        "revision_number",
        "name",
        "description",
        "document_type",
        "created_at",
        "updated_at",
    }
    assert "uq_requirements_organization_id_id" in requirements_unique
    assert "uq_requirements_org_normalized_name" in requirements_unique
    assert "uq_requirement_revisions_organization_id_id" in revision_unique
    assert "uq_requirement_revisions_org_requirement_number" in revision_unique
    assert any(
        foreign_key["name"] == "fk_requirements_current_revision"
        and foreign_key["constrained_columns"]
        == ["organization_id", "id", "current_revision_number"]
        and foreign_key["referred_table"] == "requirement_revisions"
        and foreign_key["referred_columns"]
        == ["organization_id", "requirement_id", "revision_number"]
        and foreign_key["options"].get("deferrable")
        and foreign_key["options"].get("initially") == "DEFERRED"
        for foreign_key in requirements_foreign_keys
    )
    assert any(
        foreign_key["name"] == "fk_requirement_revisions_organization_requirement"
        and foreign_key["constrained_columns"] == ["organization_id", "requirement_id"]
        and foreign_key["referred_table"] == "requirements"
        and foreign_key["referred_columns"] == ["organization_id", "id"]
        for foreign_key in revision_foreign_keys
    )
    assert "ck_requirement_revisions_document_type" in revision_checks
    assert all(rls_states[table_name] == (True, True) for table_name in rls_states)
    assert not revision_update_granted


async def test_assignment_schema_is_tenant_scoped_and_constrained(
    async_engine: AsyncEngine,
) -> None:
    async with async_engine.connect() as connection:

        def get_schema(connection):
            inspector = inspect(connection)
            assignment_columns = {
                column["name"] for column in inspector.get_columns("vendor_requirement_assignments")
            }
            assignment_unique = {
                constraint["name"]
                for constraint in inspector.get_unique_constraints("vendor_requirement_assignments")
            }
            revision_unique = {
                constraint["name"]
                for constraint in inspector.get_unique_constraints("requirement_revisions")
            }
            assignment_foreign_keys = inspector.get_foreign_keys("vendor_requirement_assignments")
            assignment_checks = {
                constraint["name"]
                for constraint in inspector.get_check_constraints("vendor_requirement_assignments")
            }
            assignment_indexes = inspector.get_indexes("vendor_requirement_assignments")
            return (
                assignment_columns,
                assignment_unique,
                revision_unique,
                assignment_foreign_keys,
                assignment_checks,
                assignment_indexes,
            )

        (
            assignment_columns,
            assignment_unique,
            revision_unique,
            assignment_foreign_keys,
            assignment_checks,
            assignment_indexes,
        ) = await connection.run_sync(get_schema)

        rls_result = await connection.execute(
            text("""
                SELECT relrowsecurity, relforcerowsecurity
                FROM pg_class WHERE oid = 'vendor_requirement_assignments'::regclass
            """)
        )
        rls_enabled, rls_forced = rls_result.one()
        policy_exists = await connection.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_policies
                    WHERE tablename = 'vendor_requirement_assignments'
                )
                """)
        )
        can_update = await connection.scalar(
            text(
                "SELECT has_table_privilege(current_user, "
                "'vendor_requirement_assignments', 'UPDATE')"
            )
        )

    assert assignment_columns == {
        "id",
        "organization_id",
        "vendor_id",
        "requirement_id",
        "requirement_revision_id",
        "deactivated_at",
        "deactivated_by_user_id",
        "created_at",
        "updated_at",
    }
    assert "uq_vendor_requirement_assignments_organization_id_id" in assignment_unique
    assert "uq_requirement_revisions_org_requirement_id" in revision_unique
    assert {foreign_key["name"] for foreign_key in assignment_foreign_keys} == {
        "fk_vendor_requirement_assignments_organization_vendor",
        "fk_vendor_requirement_assignments_organization_requirement",
        "fk_vendor_requirement_assignments_requirement_revision",
        "fk_vendor_requirement_assignments_deactivated_by_user",
    }
    assert "ck_vendor_requirement_assignments_deactivation_actor" in assignment_checks
    active_index = next(
        index
        for index in assignment_indexes
        if index["name"] == "uq_vendor_requirement_assignments_active"
    )
    assert active_index["unique"]
    assert rls_enabled
    assert rls_forced
    assert policy_exists
    assert can_update


async def test_security_events_are_insert_only_for_app_role(
    async_engine: AsyncEngine,
    migration_engine: AsyncEngine,
) -> None:
    security_event_id = uuid4()
    async with async_engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO security_events (
                    id, actor_type, action, resource_type, metadata
                ) VALUES (
                    :id, 'system', 'auth.registration', 'user', '{}'::jsonb
                )
                """),
            {"id": security_event_id},
        )

    with pytest.raises(DBAPIError, match="permission denied"):
        async with async_engine.connect() as connection:
            await connection.execute(
                text("SELECT id FROM security_events WHERE id = :id"),
                {"id": security_event_id},
            )

    for statement in (
        "UPDATE security_events SET action = 'tampered' WHERE id = :id",
        "DELETE FROM security_events WHERE id = :id",
    ):
        with pytest.raises(DBAPIError, match="security_events are append-only"):
            async with migration_engine.begin() as connection:
                await connection.execute(text(statement), {"id": security_event_id})


def test_m2_migration_upgrades_seeded_m1_database(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "e5f6a7b8c9d0")
    user_id, organization_id = uuid4(), uuid4()

    async def seed_m1_data() -> None:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text("""
                        INSERT INTO users (
                            id, email, password_hash, first_name, last_name,
                            first_name_normalized, last_name_normalized
                        ) VALUES (
                            :user_id, 'seeded-m1@example.test', 'test-hash',
                            'Seeded', 'M1', 'seeded', 'm1'
                        )
                        """),
                    {"user_id": user_id},
                )
                await connection.execute(
                    text("""
                        INSERT INTO organizations (id, name, domain)
                        VALUES (
                            :organization_id,
                            'Seeded M1 organization',
                            'seeded-m1.example.test'
                        )
                        """),
                    {"organization_id": organization_id},
                )
                await connection.execute(
                    text("""
                        INSERT INTO memberships (organization_id, user_id, role)
                        VALUES (:organization_id, :user_id, 'admin')
                        """),
                    {"organization_id": organization_id, "user_id": user_id},
                )
        finally:
            await engine.dispose()

    asyncio.run(seed_m1_data())
    command.upgrade(alembic_config, "head")

    async def verify_upgrade() -> None:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                assert (
                    await connection.scalar(
                        text("SELECT count(*) FROM users WHERE id = :user_id"),
                        {"user_id": user_id},
                    )
                    == 1
                )
                assert (
                    await connection.scalar(
                        text("""
                        SELECT count(*) FROM memberships
                        WHERE organization_id = :organization_id AND user_id = :user_id
                        """),
                        {"organization_id": organization_id, "user_id": user_id},
                    )
                    == 1
                )
                assert await connection.scalar(
                    text("SELECT to_regclass('public.vendors') IS NOT NULL")
                )
                assert await connection.scalar(
                    text("SELECT to_regclass('public.vendor_requirement_assignments') IS NOT NULL")
                )
                for table_name in (
                    "vendors",
                    "vendor_contacts",
                    "requirements",
                    "requirement_revisions",
                    "vendor_requirement_assignments",
                ):
                    rls_state = await connection.execute(
                        text("""
                            SELECT relrowsecurity, relforcerowsecurity
                            FROM pg_class WHERE oid = to_regclass(:table_name)
                            """),
                        {"table_name": f"public.{table_name}"},
                    )
                    assert rls_state.one() == (True, True)
        finally:
            await engine.dispose()

    asyncio.run(verify_upgrade())


def test_security_migration_downgrade_removes_roles_and_rls(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "4cd743f50cd6")

    async def verify_downgrade() -> tuple[bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                role_exists = await connection.scalar(
                    text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clearproof_app')")
                )
                rls_enabled = await connection.scalar(
                    text("SELECT relrowsecurity FROM pg_class WHERE oid = 'memberships'::regclass")
                )
                return bool(role_exists), bool(rls_enabled)
        finally:
            await engine.dispose()

    role_exists, rls_enabled = asyncio.run(verify_downgrade())
    assert not role_exists
    assert not rls_enabled


def test_vendor_migration_downgrade_preserves_m1_security(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "e5f6a7b8c9d0")

    async def verify_downgrade() -> tuple[bool, bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                vendor_table_exists = await connection.scalar(
                    text("SELECT to_regclass('public.vendors') IS NOT NULL")
                )
                role_exists = await connection.scalar(
                    text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clearproof_app')")
                )
                rls_enabled = await connection.scalar(
                    text("SELECT relrowsecurity FROM pg_class WHERE oid = 'memberships'::regclass")
                )
                return bool(vendor_table_exists), bool(role_exists), bool(rls_enabled)
        finally:
            await engine.dispose()

    vendor_table_exists, role_exists, rls_enabled = asyncio.run(verify_downgrade())
    assert not vendor_table_exists
    assert role_exists
    assert rls_enabled


def test_vendor_contacts_migration_downgrade_preserves_vendor_schema(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f2a3b4c5d6e7")

    async def verify_downgrade() -> tuple[bool, bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                contact_table_exists = await connection.scalar(
                    text("SELECT to_regclass('public.vendor_contacts') IS NOT NULL")
                )
                vendor_table_exists = await connection.scalar(
                    text("SELECT to_regclass('public.vendors') IS NOT NULL")
                )
                rls_enabled = await connection.scalar(
                    text("SELECT relrowsecurity FROM pg_class WHERE oid = 'vendors'::regclass")
                )
                return (
                    bool(contact_table_exists),
                    bool(vendor_table_exists),
                    bool(rls_enabled),
                )
        finally:
            await engine.dispose()

    contact_table_exists, vendor_table_exists, rls_enabled = asyncio.run(verify_downgrade())
    assert not contact_table_exists
    assert vendor_table_exists
    assert rls_enabled


def test_requirements_migration_downgrade_preserves_contact_schema(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f3a4b5c6d7e8")

    async def verify_downgrade() -> tuple[bool, bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                requirements_exist = await connection.scalar(
                    text("SELECT to_regclass('public.requirements') IS NOT NULL")
                )
                revisions_exist = await connection.scalar(
                    text("SELECT to_regclass('public.requirement_revisions') IS NOT NULL")
                )
                contacts_rls_enabled = await connection.scalar(
                    text(
                        "SELECT relrowsecurity FROM pg_class "
                        "WHERE oid = 'vendor_contacts'::regclass"
                    )
                )
                return (
                    bool(requirements_exist),
                    bool(revisions_exist),
                    bool(contacts_rls_enabled),
                )
        finally:
            await engine.dispose()

    requirements_exist, revisions_exist, contacts_rls_enabled = asyncio.run(verify_downgrade())
    assert not requirements_exist
    assert not revisions_exist
    assert contacts_rls_enabled


def test_assignment_migration_downgrade_preserves_requirement_schema(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f4b5c6d7e8f9")

    async def verify_downgrade() -> tuple[bool, bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                assignments_exist = await connection.scalar(
                    text("SELECT to_regclass('public.vendor_requirement_assignments') IS NOT NULL")
                )
                requirements_exist = await connection.scalar(
                    text("SELECT to_regclass('public.requirements') IS NOT NULL")
                )
                revision_constraint_exists = await connection.scalar(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'uq_requirement_revisions_org_requirement_id'
                        )
                        """)
                )
                return (
                    bool(assignments_exist),
                    bool(requirements_exist),
                    bool(revision_constraint_exists),
                )
        finally:
            await engine.dispose()

    assignments_exist, requirements_exist, revision_constraint_exists = asyncio.run(
        verify_downgrade()
    )
    assert not assignments_exist
    assert requirements_exist
    assert not revision_constraint_exists


def test_idempotency_action_scope_migration_downgrade_restores_previous_constraint(
    alembic_config,
    migrated_database_url: str,
    postgres_database_url: str,
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f5c6d7e8f9a0")

    async def verify_constraints() -> tuple[bool, bool, bool]:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                old_constraint_exists = await connection.scalar(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'uq_idempotency_keys_org_key'
                        )
                        """)
                )
                new_constraint_exists = await connection.scalar(
                    text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_constraint
                            WHERE conname = 'uq_idempotency_keys_org_action_key'
                        )
                        """)
                )
                delete_privilege = await connection.scalar(
                    text("""
                        SELECT has_table_privilege(
                            'clearproof_app', 'idempotency_keys', 'DELETE'
                        )
                        """)
                )
                return (
                    bool(old_constraint_exists),
                    bool(new_constraint_exists),
                    bool(delete_privilege),
                )
        finally:
            await engine.dispose()

    old_constraint_exists, new_constraint_exists, delete_privilege = asyncio.run(
        verify_constraints()
    )
    assert old_constraint_exists
    assert not new_constraint_exists
    assert not delete_privilege
