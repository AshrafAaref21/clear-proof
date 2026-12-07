import asyncio
from collections.abc import AsyncGenerator

from app.api.v1.documents import _DownloadResponse
from app.services.document_versions import DocumentDownload


async def test_download_response_closes_stream_on_client_disconnect() -> None:
    first_chunk = asyncio.Event()
    generator_closed = asyncio.Event()
    manager_closed = asyncio.Event()

    async def chunks() -> AsyncGenerator[bytes, None]:
        try:
            yield b"first"
            await asyncio.Event().wait()
        finally:
            generator_closed.set()

    class Manager:
        async def __aenter__(self):
            raise AssertionError("already entered")

        async def __aexit__(self, *args):
            manager_closed.set()

    async def receive():
        await first_chunk.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            first_chunk.set()

    download = DocumentDownload(
        original_filename="report.pdf",
        content_type="application/pdf",
        byte_size=10,
        chunks=chunks(),
    )
    response = _DownloadResponse(Manager(), download)
    await asyncio.wait_for(
        response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send),
        timeout=5,
    )
    assert generator_closed.is_set()
    assert manager_closed.is_set()
