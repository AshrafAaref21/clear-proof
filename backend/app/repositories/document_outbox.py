import hashlib
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document_outbox import DocumentOutbox
from app.models.documents import DocumentVersion


class DocumentOutboxRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_temporary_key(
        self, organization_id: UUID, temporary_key: str, *, wait: bool
    ) -> bool:
        digest = hashlib.sha256(f"{organization_id}:{temporary_key}".encode()).digest()
        lock_id = int.from_bytes(digest[:8], byteorder="big", signed=True)
        if wait:
            await self._session.execute(select(func.pg_advisory_xact_lock(lock_id)))
            return True
        return bool(await self._session.scalar(select(func.pg_try_advisory_xact_lock(lock_id))))

    def create(
        self, organization_id: UUID, document_version_id: UUID, temporary_key: str
    ) -> DocumentOutbox:
        outbox = DocumentOutbox(
            id=uuid4(),
            organization_id=organization_id,
            document_version_id=document_version_id,
            temporary_key=temporary_key,
            payload={
                "organization_id": str(organization_id),
                "document_version_id": str(document_version_id),
                "event_type": "document_version.uploaded",
            },
        )
        self._session.add(outbox)
        return outbox

    async def get_for_update(
        self, organization_id: UUID, outbox_id: UUID
    ) -> tuple[DocumentOutbox, DocumentVersion] | None:
        result = await self._session.execute(
            select(DocumentOutbox, DocumentVersion)
            .join(
                DocumentVersion,
                (DocumentVersion.organization_id == DocumentOutbox.organization_id)
                & (DocumentVersion.id == DocumentOutbox.document_version_id),
            )
            .where(
                DocumentOutbox.organization_id == organization_id,
                DocumentOutbox.id == outbox_id,
            )
            .with_for_update(of=DocumentOutbox)
        )
        row = result.one_or_none()
        return (row[0], row[1]) if row is not None else None

    async def list_pending_finalization(self, organization_id: UUID, *, limit: int) -> list[UUID]:
        result = await self._session.scalars(
            select(DocumentOutbox.id)
            .where(
                DocumentOutbox.organization_id == organization_id,
                DocumentOutbox.status == "pending",
                DocumentOutbox.finalized_at.is_(None),
            )
            .order_by(DocumentOutbox.created_at, DocumentOutbox.id)
            .limit(limit)
        )
        return list(result.all())

    async def get_by_version(
        self, organization_id: UUID, document_version_id: UUID
    ) -> DocumentOutbox | None:
        return await self._session.scalar(
            select(DocumentOutbox).where(
                DocumentOutbox.organization_id == organization_id,
                DocumentOutbox.document_version_id == document_version_id,
            )
        )

    async def key_is_referenced(self, organization_id: UUID, key: str) -> bool:
        outbox_id = await self._session.scalar(
            select(DocumentOutbox.id)
            .where(
                DocumentOutbox.organization_id == organization_id,
                DocumentOutbox.temporary_key == key,
            )
            .limit(1)
        )
        if outbox_id is not None:
            return True
        version_id = await self._session.scalar(
            select(DocumentVersion.id)
            .where(
                DocumentVersion.organization_id == organization_id,
                DocumentVersion.object_key == key,
            )
            .limit(1)
        )
        return version_id is not None
