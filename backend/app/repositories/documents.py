from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import InvalidCursor, decode_cursor, encode_cursor
from app.models.documents import Document, DocumentVersion
from app.models.requirements import RequirementDocumentType


def _normalize_custom_label(
    document_type: RequirementDocumentType, custom_type_label: str | None
) -> tuple[str | None, str | None]:
    if document_type == RequirementDocumentType.OTHER:
        if custom_type_label is None or not custom_type_label.strip():
            raise ValueError("other requires a custom type label")
        custom_type_label = custom_type_label.strip()
        normalized_label = custom_type_label.casefold()
        if len(custom_type_label) > 255 or len(normalized_label) > 255:
            raise ValueError("custom type label is too long")
        return custom_type_label, normalized_label
    if custom_type_label is not None:
        raise ValueError("custom type label is only allowed for other")
    return None, None


class DocumentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        organization_id: UUID,
        *,
        vendor_id: UUID,
        document_type: RequirementDocumentType,
        custom_type_label: str | None = None,
    ) -> Document | None:
        custom_type_label, normalized_label = _normalize_custom_label(
            document_type, custom_type_label
        )

        document_id = await self._session.scalar(
            insert(Document)
            .values(
                id=uuid4(),
                organization_id=organization_id,
                vendor_id=vendor_id,
                document_type=document_type,
                custom_type_label=custom_type_label,
                normalized_custom_type_label=normalized_label,
            )
            .on_conflict_do_nothing()
            .returning(Document.id)
        )
        if document_id is None:
            return None
        return await self.get_by_id(organization_id, document_id)

    async def get_by_id(self, organization_id: UUID, document_id: UUID) -> Document | None:
        return await self._session.scalar(
            select(Document).where(
                Document.organization_id == organization_id,
                Document.id == document_id,
            )
        )

    async def find_duplicates(
        self, organization_id: UUID, vendor_id: UUID, sha256: str
    ) -> list[DocumentVersion]:
        result = await self._session.scalars(
            select(DocumentVersion)
            .join(
                Document,
                (Document.organization_id == DocumentVersion.organization_id)
                & (Document.id == DocumentVersion.document_id),
            )
            .where(
                DocumentVersion.organization_id == organization_id,
                Document.organization_id == organization_id,
                Document.vendor_id == vendor_id,
                DocumentVersion.sha256 == sha256,
            )
            .order_by(DocumentVersion.created_at, DocumentVersion.id)
        )
        return list(result.all())

    async def get_by_slot(
        self,
        organization_id: UUID,
        vendor_id: UUID,
        document_type: RequirementDocumentType,
        custom_type_label: str | None,
    ) -> Document | None:
        _, normalized_label = _normalize_custom_label(document_type, custom_type_label)
        return await self._session.scalar(
            select(Document).where(
                Document.organization_id == organization_id,
                Document.vendor_id == vendor_id,
                Document.document_type == document_type,
                Document.normalized_custom_type_label == normalized_label,
            )
        )

    async def append_version(
        self,
        organization_id: UUID,
        document_id: UUID,
        *,
        object_key: str,
        original_filename: str,
        content_type: str,
        byte_size: int,
        sha256: str,
        page_count: int | None,
        uploaded_by_user_id: UUID,
    ) -> DocumentVersion | None:
        document = await self._session.scalar(
            select(Document)
            .where(Document.organization_id == organization_id, Document.id == document_id)
            .with_for_update()
        )
        if document is None:
            return None
        last_number = await self._session.scalar(
            select(func.max(DocumentVersion.version_number)).where(
                DocumentVersion.organization_id == organization_id,
                DocumentVersion.document_id == document_id,
            )
        )
        version = DocumentVersion(
            id=uuid4(),
            organization_id=organization_id,
            document_id=document_id,
            version_number=(last_number or 0) + 1,
            object_key=object_key,
            original_filename=original_filename,
            content_type=content_type,
            byte_size=byte_size,
            sha256=sha256,
            page_count=page_count,
            uploaded_by_user_id=uploaded_by_user_id,
        )
        self._session.add(version)
        await self._session.flush()
        return version

    async def get_current_version(
        self, organization_id: UUID, document_id: UUID
    ) -> DocumentVersion | None:
        return await self._session.scalar(
            select(DocumentVersion)
            .where(
                DocumentVersion.organization_id == organization_id,
                DocumentVersion.document_id == document_id,
                DocumentVersion.archived_at.is_(None),
            )
            .order_by(DocumentVersion.version_number.desc())
            .limit(1)
        )

    async def get_version(
        self, organization_id: UUID, version_id: UUID, *, for_update: bool = False
    ) -> DocumentVersion | None:
        statement = select(DocumentVersion).where(
            DocumentVersion.organization_id == organization_id,
            DocumentVersion.id == version_id,
        )
        if for_update:
            statement = statement.with_for_update()
        return await self._session.scalar(statement)

    async def list_versions(
        self,
        organization_id: UUID,
        document_id: UUID,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[list[DocumentVersion], str | None]:
        statement = select(DocumentVersion).where(
            DocumentVersion.organization_id == organization_id,
            DocumentVersion.document_id == document_id,
        )
        if cursor is not None:
            position = decode_cursor(cursor)
            if (
                set(position) != {"organization_id", "document_id", "version_number"}
                or position["organization_id"] != str(organization_id)
                or position["document_id"] != str(document_id)
            ):
                raise InvalidCursor("Invalid pagination cursor")
            try:
                number = int(position["version_number"])
                if number < 1:
                    raise ValueError
            except ValueError as error:
                raise InvalidCursor("Invalid pagination cursor") from error
            statement = statement.where(DocumentVersion.version_number < number)
        result = await self._session.scalars(
            statement.order_by(DocumentVersion.version_number.desc()).limit(limit + 1)
        )
        versions = list(result.all())
        page = versions[:limit]
        next_cursor = None
        if len(versions) > limit and page:
            next_cursor = encode_cursor(
                {
                    "organization_id": str(organization_id),
                    "document_id": str(document_id),
                    "version_number": str(page[-1].version_number),
                }
            )
        return page, next_cursor
