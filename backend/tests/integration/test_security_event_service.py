from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.services.security_events import record_security_event


async def test_security_event_commits_with_the_callers_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    async with async_session_factory() as session, session.begin():
        recorded_id = await record_security_event(
            session,
            action="auth.registration",
            actor_type="system",
            resource_type="user",
            resource_id=uuid4(),
            metadata={"outcome": "created"},
        )
        assert isinstance(recorded_id, UUID)

        async with migration_engine.connect() as connection:
            visible_before_commit = await connection.scalar(
                text("SELECT count(*) FROM security_events WHERE id = :id"),
                {"id": recorded_id},
            )
        assert visible_before_commit == 0

    async with migration_engine.connect() as connection:
        visible_after_commit = await connection.scalar(
            text("SELECT count(*) FROM security_events WHERE id = :id"),
            {"id": recorded_id},
        )
    assert visible_after_commit == 1


async def test_security_event_rolls_back_with_the_callers_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    event_id = None
    with pytest.raises(RuntimeError, match="rollback test"):
        async with async_session_factory() as session, session.begin():
            event_id = await record_security_event(
                session,
                action="auth.registration",
                actor_type="system",
            )
            raise RuntimeError("rollback test")

    assert event_id is not None
    async with migration_engine.connect() as connection:
        visible_after_rollback = await connection.scalar(
            text("SELECT count(*) FROM security_events WHERE id = :id"),
            {"id": event_id},
        )
    assert visible_after_rollback == 0


async def test_security_event_requires_an_active_transaction(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="caller-owned transaction"):
            await record_security_event(
                session,
                action="auth.registration",
                actor_type="system",
            )
