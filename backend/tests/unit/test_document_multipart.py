from typing import Any

import pytest
from fastapi import Request
from starlette.requests import ClientDisconnect

from app.api.document_multipart import (
    InvalidDocumentMultipart,
    parse_document_multipart,
)
from app.documents.validation import MAX_UPLOAD_BYTES, DocumentLimitExceeded

BOUNDARY = b"clearproof-test-boundary"


def make_request(body: bytes, *, chunk_size: int = 1024, disconnect: bool = False) -> Request:
    position = 0

    async def receive() -> dict[str, Any]:
        nonlocal position
        if position >= len(body) and disconnect:
            return {"type": "http.disconnect"}
        chunk = body[position : position + chunk_size]
        position += len(chunk)
        return {
            "type": "http.request",
            "body": chunk,
            "more_body": position < len(body) or disconnect,
        }

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/upload",
        "raw_path": b"/upload",
        "query_string": b"",
        "headers": [(b"content-type", b"multipart/form-data; boundary=" + BOUNDARY)],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
    }
    return Request(scope, receive)


def part(name: bytes, data: bytes, *, filename: bytes | None = None) -> bytes:
    disposition = b'Content-Disposition: form-data; name="' + name + b'"'
    if filename is not None:
        disposition += b'; filename="' + filename + b'"'
    return b"--" + BOUNDARY + b"\r\n" + disposition + b"\r\n\r\n" + data + b"\r\n"


def end() -> bytes:
    return b"--" + BOUNDARY + b"--\r\n"


async def test_incremental_multipart_accepts_fields_after_file() -> None:
    body = (
        part(b"file", b"sample", filename=b"example.pdf")
        + part(b"document_type", b"contract")
        + end()
    )
    async with parse_document_multipart(
        make_request(body, chunk_size=3), allowed_fields=frozenset({"document_type"})
    ) as upload:
        assert upload.filename == "example.pdf"
        assert upload.declared_mime is None
        assert upload.fields == {"document_type": "contract"}
        assert upload.file.read() == b"sample"
        staged = upload.file
    assert staged.closed


@pytest.mark.parametrize("size", [MAX_UPLOAD_BYTES, MAX_UPLOAD_BYTES + 1])
async def test_multipart_enforces_file_size_while_parsing(size: int) -> None:
    body = part(b"file", b"a" * size, filename=b"example.pdf") + end()
    request = make_request(body, chunk_size=64 * 1024)
    if size == MAX_UPLOAD_BYTES:
        async with parse_document_multipart(request, allowed_fields=frozenset()) as upload:
            assert upload.file.seek(0, 2) == MAX_UPLOAD_BYTES
    else:
        with pytest.raises(DocumentLimitExceeded):
            async with parse_document_multipart(request, allowed_fields=frozenset()):
                pass


@pytest.mark.parametrize(
    "body",
    [
        part(b"file", b"x", filename=b"file.pdf"),
        part(b"unknown", b"x") + part(b"file", b"x", filename=b"file.pdf") + end(),
        part(b"document_type", b"contract") + part(b"document_type", b"contract") + end(),
        part(b"file", b"x", filename=b"file.pdf")
        + part(b"file", b"x", filename=b"second.pdf")
        + end(),
        part(b"document_type", b"x" * 4097) + end(),
    ],
)
async def test_multipart_rejects_incomplete_or_unexpected_parts(body: bytes) -> None:
    with pytest.raises(InvalidDocumentMultipart):
        async with parse_document_multipart(
            make_request(body), allowed_fields=frozenset({"document_type"})
        ):
            pass


async def test_disconnect_closes_temporary_staging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import document_multipart

    original = document_multipart.tempfile.TemporaryFile
    files = []

    def tracked(*args: Any, **kwargs: Any):
        result = original(*args, **kwargs)
        files.append(result)
        return result

    monkeypatch.setattr(document_multipart.tempfile, "TemporaryFile", tracked)
    request = make_request(part(b"file", b"partial", filename=b"file.pdf"), disconnect=True)
    with pytest.raises(ClientDisconnect):
        async with parse_document_multipart(request, allowed_fields=frozenset()):
            pass
    assert len(files) == 1 and files[0].closed
