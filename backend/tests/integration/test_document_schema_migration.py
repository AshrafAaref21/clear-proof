import asyncio
from uuid import uuid4

from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


async def test_document_schema_on_fresh_database(async_engine: AsyncEngine) -> None:
    async with async_engine.connect() as connection:

        def schema(sync_connection):
            inspector = inspect(sync_connection)
            return {
                table: {
                    "columns": {column["name"] for column in inspector.get_columns(table)},
                    "foreign_keys": inspector.get_foreign_keys(table),
                    "uniques": inspector.get_unique_constraints(table),
                    "indexes": inspector.get_indexes(table),
                }
                for table in ("documents", "document_versions")
            }

        tables = await connection.run_sync(schema)
        assert {
            "organization_id",
            "vendor_id",
            "document_type",
            "custom_type_label",
        } <= tables["documents"]["columns"]
        assert {
            "organization_id",
            "document_id",
            "version_number",
            "object_key",
            "sha256",
            "archived_at",
        } <= tables["document_versions"]["columns"]
        for table_name in tables:
            row = await connection.execute(
                text("""
                SELECT relrowsecurity, relforcerowsecurity FROM pg_class
                WHERE oid = to_regclass(:name)
                """),
                {"name": table_name},
            )
            assert row.one() == (True, True)
        assert any(
            foreign_key["constrained_columns"] == ["organization_id", "vendor_id"]
            and foreign_key["referred_table"] == "vendors"
            for foreign_key in tables["documents"]["foreign_keys"]
        )
        assert any(
            foreign_key["constrained_columns"] == ["organization_id", "document_id"]
            and foreign_key["referred_table"] == "documents"
            for foreign_key in tables["document_versions"]["foreign_keys"]
        )
        assert any(
            constraint["column_names"] == ["organization_id", "document_id", "version_number"]
            for constraint in tables["document_versions"]["uniques"]
        )
        assert {"uq_documents_standard_slot", "uq_documents_other_slot"} <= {
            index["name"] for index in tables["documents"]["indexes"]
        }


def test_document_migration_upgrades_seeded_m2_and_downgrades(
    alembic_config, migrated_database_url: str, postgres_database_url: str
) -> None:
    assert migrated_database_url
    command.downgrade(alembic_config, "f6a7b8c9d0e1")
    organization_id, vendor_id, user_id = uuid4(), uuid4(), uuid4()
    requirement_id, revision_id, assignment_id = uuid4(), uuid4(), uuid4()

    async def seed_and_check(upgraded: bool) -> None:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.begin() as connection:
                if not upgraded:
                    await connection.execute(
                        text("""
                            INSERT INTO users (id, email, password_hash, first_name, last_name,
                                first_name_normalized, last_name_normalized)
                            VALUES (:id, 'seeded-m2@example.test', 'hash', 'Test', 'User',
                                'test', 'user')
                            """),
                        {"id": user_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO organizations (id, name, domain) "
                            "VALUES (:id, 'Seeded M2', 'seeded-m2.test')"
                        ),
                        {"id": organization_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO memberships (organization_id, user_id, role) "
                            "VALUES (:org, :user, 'admin')"
                        ),
                        {"org": organization_id, "user": user_id},
                    )
                    await connection.execute(
                        text(
                            "INSERT INTO vendors (id, organization_id, name, normalized_name) "
                            "VALUES (:id, :org, 'Seeded vendor', 'seeded vendor')"
                        ),
                        {"id": vendor_id, "org": organization_id},
                    )
                    await connection.execute(
                        text("""
                            INSERT INTO requirements (id, organization_id, normalized_name)
                            VALUES (:id, :org, 'seeded requirement')
                            """),
                        {"id": requirement_id, "org": organization_id},
                    )
                    await connection.execute(
                        text("""
                            INSERT INTO requirement_revisions (id, organization_id, requirement_id,
                                revision_number, name, description, document_type)
                            VALUES (:id, :org, :requirement, 1, 'Seeded requirement',
                                'Seeded description', 'contract')
                            """),
                        {
                            "id": revision_id,
                            "org": organization_id,
                            "requirement": requirement_id,
                        },
                    )
                    await connection.execute(
                        text("""
                            INSERT INTO vendor_requirement_assignments
                                (id, organization_id, vendor_id, requirement_id,
                                 requirement_revision_id)
                            VALUES (:id, :org, :vendor, :requirement, :revision)
                            """),
                        {
                            "id": assignment_id,
                            "org": organization_id,
                            "vendor": vendor_id,
                            "requirement": requirement_id,
                            "revision": revision_id,
                        },
                    )
                else:
                    assert (
                        await connection.scalar(
                            text(
                                "SELECT count(*) FROM memberships "
                                "WHERE organization_id = :org AND user_id = :user"
                            ),
                            {"org": organization_id, "user": user_id},
                        )
                        == 1
                    )
                    assert (
                        await connection.scalar(
                            text(
                                "SELECT count(*) FROM vendors "
                                "WHERE id = :id AND organization_id = :org"
                            ),
                            {"id": vendor_id, "org": organization_id},
                        )
                        == 1
                    )
                    assert (
                        await connection.scalar(
                            text("""
                            SELECT count(*) FROM vendor_requirement_assignments
                            WHERE id = :id AND organization_id = :org
                              AND vendor_id = :vendor AND requirement_revision_id = :revision
                            """),
                            {
                                "id": assignment_id,
                                "org": organization_id,
                                "vendor": vendor_id,
                                "revision": revision_id,
                            },
                        )
                        == 1
                    )
                    for table in (
                        "vendors",
                        "requirements",
                        "requirement_revisions",
                        "vendor_requirement_assignments",
                        "documents",
                        "document_versions",
                        "document_outbox",
                    ):
                        result = await connection.execute(
                            text(
                                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                                "WHERE oid = to_regclass(:table)"
                            ),
                            {"table": table},
                        )
                        assert result.one() == (True, True)
        finally:
            await engine.dispose()

    asyncio.run(seed_and_check(False))
    command.upgrade(alembic_config, "head")
    asyncio.run(seed_and_check(True))
    command.downgrade(alembic_config, "f6a7b8c9d0e1")

    async def check_downgrade() -> None:
        engine = create_async_engine(postgres_database_url)
        try:
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT to_regclass('documents') IS NULL"))
                assert await connection.scalar(
                    text("SELECT to_regclass('document_versions') IS NULL")
                )
                assert (
                    await connection.scalar(
                        text("SELECT count(*) FROM vendors WHERE id = :id"),
                        {"id": vendor_id},
                    )
                    == 1
                )
                assert (
                    await connection.scalar(
                        text("SELECT count(*) FROM vendor_requirement_assignments WHERE id = :id"),
                        {"id": assignment_id},
                    )
                    == 1
                )
                result = await connection.execute(
                    text(
                        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                        "WHERE oid = 'vendors'::regclass"
                    )
                )
                assert result.one() == (True, True)
        finally:
            await engine.dispose()

    asyncio.run(check_downgrade())
