from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


@asynccontextmanager
async def tenant_session(
    session_factory: async_sessionmaker[AsyncSession], organization_id: UUID
) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session, session.begin():
        await session.execute(
            text("SELECT set_config('app.org_id', :organization_id, true)"),
            {"organization_id": str(organization_id)},
        )
        yield session


async def set_user_context(session: AsyncSession, user_id: UUID) -> None:
    if not session.in_transaction():
        raise RuntimeError("user context requires an active transaction")

    await session.execute(
        text("SELECT set_config('app.user_id', :user_id, true)"),
        {"user_id": str(user_id)},
    )


async def set_tenant_context(session: AsyncSession, organization_id: UUID) -> None:
    if not session.in_transaction():
        raise RuntimeError("tenant context requires an active transaction")

    await session.execute(
        text("SELECT set_config('app.org_id', :organization_id, true)"),
        {"organization_id": str(organization_id)},
    )
