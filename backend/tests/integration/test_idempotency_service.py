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
