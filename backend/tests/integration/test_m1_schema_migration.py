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
                )
                for constraint in inspector.get_unique_constraints(table_name)
            }
            check_constraints = {
                (table_name, constraint["name"])
                for table_name in ("memberships", "audit_events")
                for constraint in inspector.get_check_constraints(table_name)
            }
            invitation_indexes = inspector.get_indexes("invitations")
            return (
                table_names,
                unique_constraints,
                check_constraints,
                invitation_indexes,
            )

        (
            table_names,
            unique_constraints,
            check_constraints,
            invitation_indexes,
        ) = await connection.run_sync(get_schema)

    assert {
        "users",
        "organizations",
        "memberships",
        "invitations",
        "refresh_tokens",
        "password_reset_tokens",
        "audit_events",
    } <= table_names
    assert ("users", "uq_users_email") in unique_constraints
    assert ("organizations", "uq_organizations_name") in unique_constraints
    assert ("organizations", "uq_organizations_domain") in unique_constraints
    assert ("memberships", "uq_memberships_user_id") in unique_constraints
    assert ("memberships", "uq_memberships_org_user") in unique_constraints
    assert ("invitations", "uq_invitations_token_hash") in unique_constraints
    assert ("memberships", "ck_memberships_role") in check_constraints
    assert ("audit_events", "ck_audit_events_actor_type") in check_constraints
    pending_invitation_index = next(
        index for index in invitation_indexes if index["name"] == "uq_invitations_org_email_pending"
    )
    assert pending_invitation_index["unique"]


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
