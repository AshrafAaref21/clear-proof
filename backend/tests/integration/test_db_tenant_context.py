from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import tenant_session


async def test_tenant_context_is_cleared_after_commit(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    organization_id = uuid4()

    async with tenant_session(async_session_factory, organization_id) as session:
        current_organization_id = await session.scalar(
            text("SELECT current_setting('app.org_id', true)")
        )
        assert current_organization_id == str(organization_id)

    async with async_session_factory() as session:
        current_organization_id = await session.scalar(
            text("SELECT current_setting('app.org_id', true)")
        )
        assert current_organization_id in (None, "")


async def test_tenant_context_is_cleared_after_rollback(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    organization_id = uuid4()

    with pytest.raises(RuntimeError, match="rollback test"):
        async with tenant_session(async_session_factory, organization_id) as session:
            current_organization_id = await session.scalar(
                text("SELECT current_setting('app.org_id', true)")
            )
            assert current_organization_id == str(organization_id)
            raise RuntimeError("rollback test")

    async with async_session_factory() as session:
        current_organization_id = await session.scalar(
            text("SELECT current_setting('app.org_id', true)")
        )
        assert current_organization_id in (None, "")
