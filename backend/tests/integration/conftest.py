import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from app.core.config import get_settings

BACKEND_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    with PostgresContainer(
        "pgvector/pgvector:pg17",
        username="clearproof_test",
        password=uuid4().hex,
        dbname="postgres",
        driver=None,
    ) as postgres:
        yield postgres


@pytest.fixture(scope="session")
def redis_container() -> Iterator[RedisContainer]:
    with RedisContainer("redis:7-alpine") as redis:
        yield redis


@pytest.fixture(scope="session")
def redis_url(redis_container: RedisContainer) -> str:
    host = redis_container.get_container_host_ip()
    port = redis_container.get_exposed_port(redis_container.port)
    return f"redis://{host}:{port}/0"


@pytest.fixture
def postgres_database_url(postgres_container: PostgresContainer) -> Iterator[str]:
    database_name = f"clearproof_test_{uuid4().hex}"
    host = postgres_container.get_container_host_ip()
    port = postgres_container.get_exposed_port(postgres_container.port)

    async def execute_admin_statement(statement: str) -> None:
        connection = await asyncpg.connect(
            host=host,
            port=port,
            user=postgres_container.username,
            password=postgres_container.password,
            database=postgres_container.dbname,
        )
        try:
            await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(execute_admin_statement(f'CREATE DATABASE "{database_name}"'))
    database_url = (
        f"postgresql+asyncpg://{postgres_container.username}:"
        f"{postgres_container.password}@{host}:{port}/{database_name}"
    )

    try:
        yield database_url
    finally:
        asyncio.run(execute_admin_statement(f'DROP DATABASE "{database_name}" WITH (FORCE)'))


@pytest.fixture(scope="session")
def db_role_passwords() -> dict[str, str]:
    return {"app": uuid4().hex, "provisioner": uuid4().hex}


@pytest.fixture
def db_role_urls(postgres_database_url: str, db_role_passwords: dict[str, str]) -> dict[str, str]:
    base_url = make_url(postgres_database_url)
    return {
        "migration": postgres_database_url,
        "app": base_url.set(
            username="clearproof_app", password=db_role_passwords["app"]
        ).render_as_string(hide_password=False),
        "provisioner": base_url.set(
            username="clearproof_provisioner",
            password=db_role_passwords["provisioner"],
        ).render_as_string(hide_password=False),
    }


@pytest.fixture
def alembic_config(
    db_role_urls: dict[str, str],
    db_role_passwords: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Config]:
    monkeypatch.setenv("DATABASE_URL", db_role_urls["app"])
    monkeypatch.setenv("MIGRATION_DATABASE_URL", db_role_urls["migration"])
    monkeypatch.setenv("PROVISIONER_DATABASE_URL", db_role_urls["provisioner"])
    monkeypatch.setenv("APP_DB_PASSWORD", db_role_passwords["app"])
    monkeypatch.setenv("PROVISIONER_DB_PASSWORD", db_role_passwords["provisioner"])
    get_settings.cache_clear()
    yield Config(str(BACKEND_ROOT / "alembic.ini"))
    get_settings.cache_clear()


@pytest.fixture
def migrated_database_url(alembic_config: Config, db_role_urls: dict[str, str]) -> str:
    command.upgrade(alembic_config, "head")
    return db_role_urls["app"]


@pytest.fixture
async def async_engine(migrated_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(migrated_database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def migration_engine(
    migrated_database_url: str, db_role_urls: dict[str, str]
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(db_role_urls["migration"])
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def provisioner_engine(
    migrated_database_url: str, db_role_urls: dict[str, str]
) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(db_role_urls["provisioner"])
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def async_session_factory(
    async_engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, expire_on_commit=False)
