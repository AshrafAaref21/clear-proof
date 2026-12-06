from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.pagination import InvalidCursor
from app.core.policy import Principal
from app.db.session import tenant_session
from app.models.organizations import MembershipRole
from app.services.vendors import VendorOrganizationMissing, VendorService


def _principal(organization_id: UUID) -> Principal:
    return Principal(
        user_id=uuid4(),
        is_platform_staff=False,
        organization_id=organization_id,
        membership_role=MembershipRole.ADMIN,
        membership_active=True,
    )


async def test_vendor_read_service_scopes_search_archive_and_cursor(
    async_session_factory: async_sessionmaker[AsyncSession],
    migration_engine: AsyncEngine,
) -> None:
    organization_a, organization_b = uuid4(), uuid4()
    created_at = datetime(2026, 1, 1, tzinfo=UTC)
    vendor_ids = tuple(UUID(int=value) for value in range(1, 6))
    async with migration_engine.begin() as connection:
        for index, organization_id in enumerate((organization_a, organization_b)):
            await connection.execute(
                text("INSERT INTO organizations (id, name, domain) VALUES (:id, :name, :domain)"),
                {
                    "id": organization_id,
                    "name": f"Vendor service org {index}",
                    "domain": f"vendor-service-{index}.example.test",
                },
            )

        for (
            vendor_id,
            name,
            normalized_name,
            legal_name,
            website,
            reference,
            notes,
            archived_at,
        ) in (
            (
                vendor_ids[0],
                "Acme North",
                "acme north",
                "Acme Holdings",
                "https://acme.example.test",
                "Ref-Alpha",
                "notes-only-token",
                None,
            ),
            (vendor_ids[1], "Beta", "beta", None, None, None, None, None),
            (vendor_ids[2], "Gamma", "gamma", None, None, None, None, None),
            (vendor_ids[3], "Archived", "archived", None, None, None, None, created_at),
        ):
            await connection.execute(
                text("""
                    INSERT INTO vendors (
                        id, organization_id, name, normalized_name, legal_name,
                        website, external_reference, notes, created_at, archived_at
                    ) VALUES (
                        :id, :organization_id, :name, :normalized_name, :legal_name,
                        :website, :external_reference, :notes, :created_at, :archived_at
                    )
                    """),
                {
                    "id": vendor_id,
                    "organization_id": organization_a,
                    "name": name,
                    "normalized_name": normalized_name,
                    "legal_name": legal_name,
                    "website": website,
                    "external_reference": reference,
                    "notes": notes,
                    "created_at": created_at,
                    "archived_at": archived_at,
                },
            )
        await connection.execute(
            text("""
                INSERT INTO vendors (id, organization_id, name, normalized_name, created_at)
                VALUES (:id, :organization_id, 'Acme South', 'acme south', :created_at)
                """),
            {
                "id": vendor_ids[4],
                "organization_id": organization_b,
                "created_at": created_at,
            },
        )
        await connection.execute(
            text("""
                INSERT INTO vendor_contacts (
                    organization_id, vendor_id, first_name, last_name, email
                ) VALUES (
                    :organization_id, :vendor_id, 'Search', 'Only', 'contact-only@example.test'
                )
                """),
            {"organization_id": organization_a, "vendor_id": vendor_ids[0]},
        )

    principal_a = _principal(organization_a)
    async with tenant_session(async_session_factory, organization_a) as session:
        service = VendorService(session)
        first_page = await service.list_vendors(
            principal_a,
            query=None,
            include_archived=False,
            limit=2,
            cursor=None,
        )
        assert [vendor.id for vendor in first_page.items] == [
            vendor_ids[2],
            vendor_ids[1],
        ]
        assert first_page.next_cursor is not None

        second_page = await service.list_vendors(
            principal_a,
            query=None,
            include_archived=False,
            limit=2,
            cursor=first_page.next_cursor,
        )
        assert [vendor.id for vendor in second_page.items] == [vendor_ids[0]]
        assert second_page.next_cursor is None

        archived_page = await service.list_vendors(
            principal_a,
            query=None,
            include_archived=True,
            limit=10,
            cursor=None,
        )
        assert vendor_ids[3] in [vendor.id for vendor in archived_page.items]
        assert await service.get_vendor(principal_a, vendor_ids[3]) is not None
        assert await service.get_vendor(principal_a, vendor_ids[4]) is None

        for query in ("ACME NORTH", "holdings", "ref-alpha", "ACME.EXAMPLE.TEST"):
            page = await service.list_vendors(
                principal_a,
                query=query,
                include_archived=False,
                limit=10,
                cursor=None,
            )
            assert [vendor.id for vendor in page.items] == [vendor_ids[0]]

        for excluded_query in ("notes-only-token", "contact-only@example.test"):
            page = await service.list_vendors(
                principal_a,
                query=excluded_query,
                include_archived=True,
                limit=10,
                cursor=None,
            )
            assert page.items == []

    principal_b = _principal(organization_b)
    async with tenant_session(async_session_factory, organization_b) as session:
        service = VendorService(session)
        with pytest.raises(InvalidCursor, match="Invalid pagination cursor"):
            await service.list_vendors(
                principal_b,
                query=None,
                include_archived=False,
                limit=10,
                cursor=first_page.next_cursor,
            )
        assert await service.get_vendor(principal_b, vendor_ids[0]) is None


async def test_vendor_service_requires_active_organization_membership(
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    principal = Principal(user_id=uuid4(), is_platform_staff=False)
    async with async_session_factory() as session:
        service = VendorService(session)
        with pytest.raises(VendorOrganizationMissing):
            await service.get_vendor(principal, uuid4())
