import asyncio
from collections.abc import AsyncIterator
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.tokens import create_access_token
from app.db.session import tenant_session
from app.documents.validation import MAX_UPLOAD_BYTES
from app.integrations.storage import LocalStorageBackend
from app.main import create_app
from tests.integration.test_document_intake import make_pdf
from tests.integration.test_document_repository import (
    document_tenants as document_tenants,
)
from tests.unit.test_document_validation import DOCX_MIME, make_docx, make_pdf_of_size

_JWT_KEY = "document-endpoint-signing-key-with-at-least-32-bytes"


@pytest.fixture
async def document_client(
    async_session_factory: async_sessionmaker[AsyncSession],
    redis_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[FastAPI, AsyncClient]]:
    monkeypatch.setenv("JWT_SIGNING_KEY", _JWT_KEY)
    get_settings.cache_clear()
    app = create_app()
    app.state.session_factory = async_session_factory
    app.state.storage_backend = LocalStorageBackend(tmp_path)
    redis = Redis.from_url(redis_url)
    app.state.redis = redis
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield app, client
    finally:
        await redis.aclose()
        get_settings.cache_clear()


@pytest.fixture
async def document_actors(
    migration_engine: AsyncEngine,
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> dict[str, UUID]:
    organization_id = document_tenants[0][0]
    actors = {"admin": document_tenants[0][2], "other": document_tenants[1][2]}
    async with migration_engine.begin() as connection:
        for role, name, active, grant in (
            ("compliance_officer", "officer", True, False),
            ("compliance_officer", "archiver", True, True),
            ("read_only", "reader", True, False),
            ("admin", "inactive", False, False),
        ):
            user_id = uuid4()
            actors[name] = user_id
            await connection.execute(
                text("""
                INSERT INTO users (id, email, password_hash, first_name, last_name,
                    first_name_normalized, last_name_normalized)
                VALUES (:id, :email, 'hash', 'Test', 'User', 'test', 'user')
                """),
                {"id": user_id, "email": f"{user_id}@example.test"},
            )
            await connection.execute(
                text("""
                INSERT INTO memberships (organization_id, user_id, role, is_active, can_archive)
                VALUES (:org, :user, :role, :active, :grant)
                """),
                {
                    "org": organization_id,
                    "user": user_id,
                    "role": role,
                    "active": active,
                    "grant": grant,
                },
            )
    return actors


def headers(user_id: UUID, key: str | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {create_access_token(user_id, 0)}"}
    if key is not None:
        result["Idempotency-Key"] = key
    return result


def file(
    data: bytes, *, filename: str = "contract.pdf", mime: str | None = "application/pdf"
) -> dict[str, Any]:
    return {"file": (filename, data, mime)}


def make_image_only_pdf() -> bytes:
    writer = PdfWriter()
    page = writer.add_blank_page(width=100, height=100)
    image = DecodedStreamObject()
    image.set_data(b"\xff\xff\xff")
    image.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(1),
            NameObject("/Height"): NumberObject(1),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {NameObject("/Image0"): writer._add_object(image)}
            )
        }
    )
    contents = DecodedStreamObject()
    contents.set_data(b"q 100 0 0 100 0 0 cm /Image0 Do Q")
    page[NameObject("/Contents")] = writer._add_object(contents)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


async def test_image_only_pdf_upload_remains_uploaded(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    data = make_image_only_pdf()
    page = PdfReader(BytesIO(data), strict=True).pages[0]
    assert page.extract_text() == ""
    assert page["/Resources"]["/XObject"]["/Image0"].get_object()["/Subtype"] == "/Image"

    _, client = document_client
    response = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=headers(document_actors["admin"], "scanned-pdf"),
        data={"document_type": "contract"},
        files=file(data, filename="scanned.pdf"),
    )
    assert response.status_code == 202, response.text
    assert response.json()["status"] == "uploaded"
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        result = await session.execute(
            text("SELECT status, page_count FROM document_versions WHERE id = :id"),
            {"id": UUID(response.json()["version_id"])},
        )
        assert result.one() == ("uploaded", 1)


async def test_document_api_workflow_permissions_idempotency_and_download(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, client = document_client
    organization_id, vendor_id, _ = document_tenants[0]
    data = make_pdf()
    url = f"/api/v1/vendors/{vendor_id}/documents"
    response = await client.post(
        url,
        headers=headers(document_actors["admin"], "first"),
        data={"document_type": "contract"},
        files=file(data),
    )
    assert response.status_code == 202, response.text
    first = response.json()
    assert set(first) == {"document_id", "version_id", "status"}
    assert first["status"] == "uploaded"
    replay = await client.post(
        url,
        headers=headers(document_actors["admin"], "first"),
        data={"document_type": "contract"},
        files=file(data),
    )
    assert replay.status_code == 202 and replay.json() == first
    changed = await client.post(
        url,
        headers=headers(document_actors["admin"], "first"),
        data={"document_type": "contract"},
        files=file(make_pdf(2)),
    )
    assert changed.status_code == 409

    slot = await client.post(
        url,
        headers=headers(document_actors["admin"], "slot"),
        data={"document_type": "contract"},
        files=file(make_pdf(2)),
    )
    assert slot.status_code == 409 and slot.json()["document_id"] == first["document_id"]
    duplicate = await client.post(
        url,
        headers=headers(document_actors["officer"], "duplicate"),
        data={"document_type": "tax_form"},
        files=file(data),
    )
    assert duplicate.status_code == 409
    assert duplicate.headers["content-type"] == "application/problem+json"
    assert duplicate.json()["confirm_duplicate"] is True
    assert duplicate.json()["existing_versions"] == [
        {"document_id": first["document_id"], "version_id": first["version_id"]}
    ]
    confirmed = await client.post(
        url,
        headers=headers(document_actors["officer"], "confirmed"),
        data={"document_type": "tax_form", "confirm_duplicate": "true"},
        files=file(data),
    )
    assert confirmed.status_code == 202

    replace_url = f"/api/v1/documents/{first['document_id']}/versions"
    replacement = await client.post(
        replace_url,
        headers=headers(document_actors["officer"], "replace"),
        files=file(make_pdf(2), filename="résumé.pdf"),
    )
    assert replacement.status_code == 202, replacement.text
    second = replacement.json()
    replay = await client.post(
        replace_url,
        headers=headers(document_actors["officer"], "replace"),
        files=file(make_pdf(2), filename="résumé.pdf"),
    )
    assert replay.status_code == 202 and replay.json() == second

    detail_url = f"/api/v1/documents/{first['document_id']}"
    detail = await client.get(detail_url, headers=headers(document_actors["reader"]))
    assert (
        detail.status_code == 200 and detail.json()["current_version"]["id"] == second["version_id"]
    )
    assert "object_key" not in detail.text
    versions = await client.get(
        replace_url, params={"limit": 1}, headers=headers(document_actors["reader"])
    )
    assert versions.status_code == 200
    assert [item["version_number"] for item in versions.json()["items"]] == [2]
    cursor = versions.json()["next_cursor"]
    next_page = await client.get(
        replace_url,
        params={"limit": 1, "cursor": cursor},
        headers=headers(document_actors["reader"]),
    )
    assert [item["version_number"] for item in next_page.json()["items"]] == [1]
    assert next_page.json()["next_cursor"] is None
    invalid_cursor = await client.get(
        replace_url,
        params={"cursor": "bad"},
        headers=headers(document_actors["reader"]),
    )
    assert invalid_cursor.status_code == 400

    archive_url = f"/api/v1/document-versions/{second['version_id']}/archive"
    for denied in ("reader", "officer"):
        denied_response = await client.post(
            archive_url, headers=headers(document_actors[denied], "archive")
        )
        assert denied_response.status_code == 403
    archived = await client.post(
        archive_url, headers=headers(document_actors["archiver"], "archive")
    )
    assert archived.status_code == 200 and archived.json()["archived_at"] is not None
    replay = await client.post(archive_url, headers=headers(document_actors["archiver"], "archive"))
    assert replay.status_code == 200 and replay.json() == archived.json()
    detail = await client.get(detail_url, headers=headers(document_actors["reader"]))
    assert detail.json()["current_version"]["id"] == first["version_id"]
    archived_duplicate = await client.post(
        url,
        headers=headers(document_actors["officer"], "archived-duplicate"),
        data={"document_type": "other", "custom_type_label": "Archived check"},
        files=file(make_pdf(2)),
    )
    assert archived_duplicate.status_code == 409
    assert archived_duplicate.json()["existing_versions"] == [
        {"document_id": first["document_id"], "version_id": second["version_id"]}
    ]

    download_url = f"/api/v1/document-versions/{second['version_id']}/download"
    for role in ("admin", "officer", "reader"):
        download = await client.get(
            download_url,
            headers={**headers(document_actors[role]), "Range": "bytes=0-1"},
        )
        assert download.status_code == 200 and download.content == make_pdf(2)
        assert download.headers["content-type"] == "application/pdf"
        assert download.headers["x-content-type-options"] == "nosniff"
        assert "attachment;" in download.headers["content-disposition"]
        assert "r%C3%A9sum%C3%A9.pdf" in download.headers["content-disposition"]
        assert "content-range" not in download.headers

    async with tenant_session(async_session_factory, organization_id) as session:
        counts = await session.execute(
            text("""
            SELECT action, count(*) FROM audit_events
            WHERE action IN ('document_version.uploaded', 'document_version.archived',
                             'document_version.downloaded') GROUP BY action
            """)
        )
        assert dict(counts.all()) == {
            "document_version.uploaded": 3,
            "document_version.archived": 1,
            "document_version.downloaded": 3,
        }


async def test_document_api_hides_cross_tenant_resources_before_role_checks(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    _, client = document_client
    vendor_id = document_tenants[0][1]
    other_vendor = document_tenants[1][1]
    response = await client.post(
        f"/api/v1/vendors/{vendor_id}/documents",
        headers=headers(document_actors["admin"], "first"),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert response.status_code == 202, response.text
    document_id, version_id = (
        response.json()["document_id"],
        response.json()["version_id"],
    )
    for path in (
        f"/api/v1/documents/{document_id}",
        f"/api/v1/documents/{document_id}/versions",
        f"/api/v1/document-versions/{version_id}/download",
    ):
        assert (
            await client.get(path, headers=headers(document_actors["other"]))
        ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/documents/{document_id}/versions",
            headers=headers(document_actors["other"], "other"),
            files=file(make_pdf(2)),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/document-versions/{version_id}/archive",
            headers=headers(document_actors["other"], "other"),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/vendors/{other_vendor}/documents",
            headers=headers(document_actors["reader"], "cross"),
            data={"document_type": "tax_form"},
            files=file(make_pdf()),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/vendors/{vendor_id}/documents",
            headers=headers(document_actors["reader"], "own"),
            data={"document_type": "tax_form"},
            files=file(make_pdf()),
        )
    ).status_code == 403
    assert (await client.get(f"/api/v1/documents/{document_id}")).status_code == 401
    assert (
        await client.get(
            f"/api/v1/documents/{document_id}",
            headers=headers(document_actors["inactive"]),
        )
    ).status_code == 403
    other_upload = await client.post(
        f"/api/v1/vendors/{other_vendor}/documents",
        headers=headers(document_actors["other"], "other-upload"),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert other_upload.status_code == 202
    other_version = other_upload.json()["version_id"]
    assert (
        await client.post(
            f"/api/v1/document-versions/{other_version}/archive",
            headers=headers(document_actors["reader"], "cross-archive"),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/document-versions/{other_version}/archive",
            headers=headers(document_actors["reader"]),
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/document-versions/{version_id}/archive",
            headers=headers(document_actors["reader"]),
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/v1/document-versions/{version_id}/archive",
            headers=headers(document_actors["admin"]),
        )
    ).status_code == 400


async def test_every_document_route_enforces_the_role_matrix(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
) -> None:
    _, client = document_client
    vendor_id = document_tenants[0][1]
    upload_url = f"/api/v1/vendors/{vendor_id}/documents"
    initial = await client.post(
        upload_url,
        headers=headers(document_actors["admin"], "initial"),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert initial.status_code == 202
    document_id, version_id = (
        initial.json()["document_id"],
        initial.json()["version_id"],
    )
    detail_url = f"/api/v1/documents/{document_id}"
    versions_url = f"{detail_url}/versions"
    download_url = f"/api/v1/document-versions/{version_id}/download"
    archive_url = f"/api/v1/document-versions/{version_id}/archive"

    for role in ("admin", "officer", "archiver", "reader", "inactive"):
        expected = 403 if role == "inactive" else 200
        for path in (detail_url, versions_url, download_url):
            assert (
                await client.get(path, headers=headers(document_actors[role]))
            ).status_code == expected

    for index, role in enumerate(("admin", "officer", "reader", "inactive")):
        expected = 202 if role in {"admin", "officer"} else 403
        create = await client.post(
            upload_url,
            headers=headers(document_actors[role], f"create-{role}"),
            data={"document_type": "other", "custom_type_label": role},
            files=file(make_pdf(index + 2)),
        )
        assert create.status_code == expected, create.text
        replace = await client.post(
            versions_url,
            headers=headers(document_actors[role], f"replace-{role}"),
            files=file(make_pdf(index + 7)),
        )
        assert replace.status_code == expected, replace.text

    for role in ("officer", "reader", "inactive", "archiver", "admin"):
        expected = 200 if role in {"archiver", "admin"} else 403
        response = await client.post(
            archive_url, headers=headers(document_actors[role], f"archive-{role}")
        )
        assert response.status_code == expected, response.text


@pytest.mark.parametrize(
    "case",
    [
        "missing_key",
        "empty_key",
        "long_key",
        "missing_type",
        "missing_file",
        "unknown_field",
        "invalid_confirm",
    ],
)
async def test_invalid_upload_requests_do_not_create_versions_or_audit_events(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
    case: str,
) -> None:
    _, client = document_client
    request_headers = headers(document_actors["admin"], "request")
    data = {"document_type": "contract"}
    files = file(make_pdf())
    expected = 422
    if case == "missing_key":
        request_headers.pop("Idempotency-Key")
        expected = 400
    elif case == "empty_key":
        request_headers["Idempotency-Key"] = " "
        expected = 400
    elif case == "long_key":
        request_headers["Idempotency-Key"] = "x" * 256
    elif case == "missing_type":
        data = {}
    elif case == "missing_file":
        files = {"not_file": ("wrong.pdf", make_pdf(), "application/pdf")}
    elif case == "unknown_field":
        data["unexpected"] = "value"
    elif case == "invalid_confirm":
        data["confirm_duplicate"] = "maybe"
    response = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=request_headers,
        data=data,
        files=files,
    )
    assert response.status_code == expected
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        for query in (
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events",
        ):
            assert await session.scalar(text(query)) == 0


@pytest.mark.parametrize(
    "case",
    [
        "generic_pdf",
        "absent_mime",
        "docx",
        "generic_docx",
        "mismatch",
        "extension_mismatch",
        "arbitrary_zip",
        "empty",
        "corrupt",
        "encrypted",
        "50_pages",
        "51_pages",
        "oversize",
        "exact_limit",
        "docx_oversize",
        "docx_exact_limit",
    ],
)
async def test_upload_file_acceptance_matrix(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
    case: str,
) -> None:
    _, client = document_client
    from tests.integration.test_document_intake import make_pdf as pdf
    from tests.unit.test_document_validation import make_pdf as encrypted_pdf

    def arbitrary_zip() -> bytes:
        output = BytesIO()
        with ZipFile(output, "w") as archive:
            archive.writestr("file.txt", "not DOCX")
        return output.getvalue()

    cases = {
        "generic_pdf": lambda: (pdf(), "file.pdf", "application/octet-stream", 202),
        "absent_mime": lambda: (pdf(), "file.pdf", None, 202),
        "docx": lambda: (make_docx(), "file.docx", DOCX_MIME, 202),
        "generic_docx": lambda: (
            make_docx(),
            "file.docx",
            "application/octet-stream",
            202,
        ),
        "mismatch": lambda: (pdf(), "file.pdf", DOCX_MIME, 415),
        "extension_mismatch": lambda: (pdf(), "file.docx", DOCX_MIME, 415),
        "arbitrary_zip": lambda: (arbitrary_zip(), "file.docx", DOCX_MIME, 415),
        "empty": lambda: (b"", "file.pdf", "application/pdf", 422),
        "corrupt": lambda: (b"%PDF-invalid", "file.pdf", "application/pdf", 422),
        "encrypted": lambda: (
            encrypted_pdf(encrypted=True),
            "file.pdf",
            "application/pdf",
            422,
        ),
        "50_pages": lambda: (pdf(50), "file.pdf", "application/pdf", 202),
        "51_pages": lambda: (pdf(51), "file.pdf", "application/pdf", 413),
        "oversize": lambda: (
            b"x" * (MAX_UPLOAD_BYTES + 1),
            "file.pdf",
            "application/pdf",
            413,
        ),
        "exact_limit": lambda: (
            make_pdf_of_size(MAX_UPLOAD_BYTES),
            "file.pdf",
            "application/pdf",
            202,
        ),
        "docx_oversize": lambda: (
            b"x" * (MAX_UPLOAD_BYTES + 1),
            "file.docx",
            DOCX_MIME,
            413,
        ),
        "docx_exact_limit": lambda: (
            make_docx(filler_size=MAX_UPLOAD_BYTES - len(make_docx())),
            "file.docx",
            DOCX_MIME,
            202,
        ),
    }
    data, filename, mime, status = cases[case]()
    response = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=headers(document_actors["admin"], case),
        data={"document_type": "contract"},
        files=file(data, filename=filename, mime=mime),
    )
    assert response.status_code == status, response.text
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        assert await session.scalar(text("SELECT count(*) FROM document_versions")) == (
            1 if status == 202 else 0
        )
        assert await session.scalar(text("SELECT count(*) FROM document_outbox")) == (
            1 if status == 202 else 0
        )
        assert await session.scalar(text("SELECT count(*) FROM audit_events")) == (
            1 if status == 202 else 0
        )


async def test_docx_expansion_limit_returns_413_without_persisting_upload(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.documents import validation

    monkeypatch.setattr(validation, "MAX_DOCX_EXPANDED_BYTES", 1024)
    _, client = document_client
    compressed = make_docx(filler_size=2048, compression=ZIP_DEFLATED)
    assert len(compressed) < 1024
    response = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=headers(document_actors["admin"], "expanded-docx"),
        data={"document_type": "contract"},
        files=file(compressed, filename="file.docx", mime=DOCX_MIME),
    )
    assert response.status_code == 413
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        for query in (
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events",
        ):
            assert await session.scalar(text(query)) == 0


async def test_idempotency_key_length_is_checked_on_upload_and_archive(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, client = document_client
    key = "x" * 255
    created = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=headers(document_actors["admin"], key),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert created.status_code == 202
    archive_url = f"/api/v1/document-versions/{created.json()['version_id']}/archive"
    invalid = await client.post(archive_url, headers=headers(document_actors["admin"], key + "x"))
    assert invalid.status_code == 422
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM audit_events WHERE action = 'document_version.archived'")
            )
            == 0
        )
        assert (
            await session.scalar(
                text("SELECT count(*) FROM idempotency_keys WHERE action = 'documents.archive'")
            )
            == 0
        )
    archived = await client.post(archive_url, headers=headers(document_actors["admin"], key))
    assert archived.status_code == 200


async def test_upload_rate_limit_and_redis_outage_fail_closed(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = document_client
    monkeypatch.setenv("DOCUMENT_UPLOAD_LIMIT", "1")
    get_settings.cache_clear()
    url = f"/api/v1/vendors/{document_tenants[0][1]}/documents"
    first = await client.post(
        url,
        headers=headers(document_actors["admin"], "one"),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert first.status_code == 202
    limited = await client.post(
        url,
        headers=headers(document_actors["admin"], "two"),
        data={"document_type": "tax_form"},
        files=file(make_pdf(2)),
    )
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    different_user = await client.post(
        url,
        headers=headers(document_actors["officer"], "officer-one"),
        data={"document_type": "tax_form"},
        files=file(make_pdf(2)),
    )
    assert different_user.status_code == 202

    class UnavailableRedis:
        async def eval(self, *args: object, **kwargs: object) -> None:
            raise RedisConnectionError("offline")

    app.state.redis = UnavailableRedis()
    unavailable = await client.post(
        url,
        headers=headers(document_actors["officer"], "three"),
        data={"document_type": "tax_form"},
        files=file(make_pdf(2)),
    )
    assert unavailable.status_code == 503


async def test_concurrent_upload_retries_create_one_version(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
) -> None:
    _, client = document_client
    url = f"/api/v1/vendors/{document_tenants[0][1]}/documents"

    async def perform():
        return await client.post(
            url,
            headers=headers(document_actors["admin"], "concurrent"),
            data={"document_type": "contract"},
            files=file(make_pdf()),
        )

    first, replay = await asyncio.gather(perform(), perform())
    assert first.status_code == replay.status_code == 202
    assert first.json() == replay.json()
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        for query in (
            "SELECT count(*) FROM document_versions",
            "SELECT count(*) FROM document_outbox",
            "SELECT count(*) FROM audit_events",
        ):
            assert await session.scalar(text(query)) == 1


async def test_pending_storage_download_is_unavailable_without_audit(
    document_client: tuple[FastAPI, AsyncClient],
    document_actors: dict[str, UUID],
    document_tenants: list[tuple[UUID, UUID, UUID]],
    async_session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, client = document_client

    def fail_promotion(*args: object, **kwargs: object) -> None:
        raise OSError("storage offline")

    monkeypatch.setattr(app.state.storage_backend, "promote", fail_promotion)
    response = await client.post(
        f"/api/v1/vendors/{document_tenants[0][1]}/documents",
        headers=headers(document_actors["admin"], "pending"),
        data={"document_type": "contract"},
        files=file(make_pdf()),
    )
    assert response.status_code == 202
    download = await client.get(
        f"/api/v1/document-versions/{response.json()['version_id']}/download",
        headers=headers(document_actors["reader"]),
    )
    assert download.status_code == 503
    async with tenant_session(async_session_factory, document_tenants[0][0]) as session:
        assert (
            await session.scalar(
                text(
                    "SELECT count(*) FROM audit_events WHERE action = 'document_version.downloaded'"
                )
            )
            == 0
        )
