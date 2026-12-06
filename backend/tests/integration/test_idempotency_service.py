import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.db.session import tenant_session
from app.models.organizations import IdempotencyKey
from app.services.idempotency import IdempotencyKeyConflict, IdempotencyService


async def test_idempotency_replay_is_scoped_by_organization_and_action(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_a, organization_b = uuid4(), uuid4()
    async with migration_engine.begin() as connection:
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Idempotency service org {index}",
                    "domain": f"idempotency-service-{index}.example.test",
                },
            )

    async with tenant_session(async_session_factory, organization_a) as session:
        service = IdempotencyService(session)
        service.store_response(
            organization_id=organization_a,
            action="vendors.create",
            idempotency_key="shared-key",
            payload={"name": "Acme"},
            status_code=201,
            response_body={"id": "vendor-a"},
        )
        service.store_response(
            organization_id=organization_a,
            action="requirements.create",
            idempotency_key="shared-key",
            payload={"name": "Insurance"},
            status_code=201,
            response_body={"id": "requirement-a"},
        )

        vendor_replay = await service.get_replay(
            organization_id=organization_a,
            action="vendors.create",
            idempotency_key="shared-key",
            payload={"name": "Acme"},
        )
        requirement_replay = await service.get_replay(
            organization_id=organization_a,
            action="requirements.create",
            idempotency_key="shared-key",
            payload={"name": "Insurance"},
        )
        assert vendor_replay is not None
        assert vendor_replay.status_code == 201
        assert vendor_replay.response_body == {"id": "vendor-a"}
        assert requirement_replay is not None
        assert requirement_replay.response_body == {"id": "requirement-a"}

        with pytest.raises(IdempotencyKeyConflict):
            await service.get_replay(
                organization_id=organization_a,
                action="vendors.create",
                idempotency_key="shared-key",
                payload={"name": "Different payload"},
            )

        service.store_response(
            organization_id=organization_a,
            action="vendors.create",
            idempotency_key="expired-key",
            payload={"name": "Expired"},
            status_code=201,
            response_body={"id": "expired-vendor"},
        )
        await session.execute(
            update(IdempotencyKey)
            .where(
                IdempotencyKey.organization_id == organization_a,
                IdempotencyKey.action == "vendors.create",
                IdempotencyKey.key == "expired-key",
            )
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        assert (
            await service.get_replay(
                organization_id=organization_a,
                action="vendors.create",
                idempotency_key="expired-key",
                payload={"name": "Expired"},
            )
            is None
        )

    async with tenant_session(async_session_factory, organization_b) as session:
        service = IdempotencyService(session)
        assert (
            await service.get_replay(
                organization_id=organization_b,
                action="vendors.create",
                idempotency_key="shared-key",
                payload={"name": "Acme"},
            )
            is None
        )
        service.store_response(
            organization_id=organization_b,
            action="vendors.create",
            idempotency_key="shared-key",
            payload={"name": "Acme"},
            status_code=201,
            response_body={"id": "vendor-b"},
        )


async def test_concurrent_first_use_of_idempotency_key_replays_first_response(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_id = uuid4()
    async with migration_engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
            {
                "id": organization_id,
                "name": "Concurrent idempotency org",
                "domain": "concurrent-idempotency.example.test",
            },
        )

    async def perform_first_use() -> dict[str, object]:
        async with tenant_session(async_session_factory, organization_id) as session:
            service = IdempotencyService(session)
            replay = await service.get_replay(
                organization_id=organization_id,
                action="vendors.create",
                idempotency_key="concurrent-first-use",
                payload={"name": "Concurrent vendor"},
            )
            if replay is not None:
                return replay.response_body

            await asyncio.sleep(0.05)
            response_body = {"id": str(uuid4())}
            service.store_response(
                organization_id=organization_id,
                action="vendors.create",
                idempotency_key="concurrent-first-use",
                payload={"name": "Concurrent vendor"},
                status_code=201,
                response_body=response_body,
            )
            return response_body

    responses = await asyncio.gather(perform_first_use(), perform_first_use())

    assert responses[0] == responses[1]
    async with migration_engine.connect() as connection:
        assert (
            await connection.scalar(
                text("""
                SELECT count(*) FROM idempotency_keys
                WHERE organization_id = :organization_id
                  AND action = 'vendors.create'
                  AND key = 'concurrent-first-use'
                """),
                {"organization_id": organization_id},
            )
            == 1
        )
