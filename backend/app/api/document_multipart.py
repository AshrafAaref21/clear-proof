import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import BinaryIO, cast

from fastapi import Request
from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from app.documents.validation import CHUNK_SIZE, MAX_UPLOAD_BYTES, DocumentLimitExceeded
from app.services.document_intake import _run_blocking

_MAX_OVERHEAD = 256 * 1024
_MAX_HEADER = 16 * 1024
_MAX_FIELD = 4096
_MAX_PARTS = 8


class InvalidDocumentMultipart(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class DocumentMultipart:
    file: BinaryIO
    filename: str
    declared_mime: str | None
    fields: dict[str, str]


@asynccontextmanager
async def parse_document_multipart(
    request: Request, *, allowed_fields: frozenset[str]
) -> AsyncIterator[DocumentMultipart]:
    content_type = request.headers.get("content-type", "").encode("latin-1")
    media_type, options = parse_options_header(content_type)
    boundary = options.get(b"boundary")
    if media_type.lower() != b"multipart/form-data" or not boundary:
        raise InvalidDocumentMultipart("Expected multipart form data")
    if len(boundary) > 200:
        raise InvalidDocumentMultipart("Invalid multipart boundary")

    with tempfile.TemporaryFile(mode="w+b") as temporary_file:
        staged = cast(BinaryIO, temporary_file)
        header_name = bytearray()
        header_value = bytearray()
        headers: dict[bytes, bytes] = {}
        fields: dict[str, str] = {}
        field_data = bytearray()
        current_name = ""
        current_is_file = False
        file_seen = False
        filename = ""
        declared_mime: str | None = None
        file_size = 0
        part_count = 0
        complete = False

        def part_begin() -> None:
            nonlocal current_name, current_is_file, part_count
            part_count += 1
            if part_count > _MAX_PARTS:
                raise InvalidDocumentMultipart("Too many multipart parts")
            headers.clear()
            header_name.clear()
            header_value.clear()
            field_data.clear()
            current_name = ""
            current_is_file = False

        def header_field(data: bytes, start: int, end: int) -> None:
            header_name.extend(data[start:end])
            if len(header_name) > _MAX_HEADER:
                raise InvalidDocumentMultipart("Multipart header too large")

        def header_data(data: bytes, start: int, end: int) -> None:
            header_value.extend(data[start:end])
            if len(header_value) > _MAX_HEADER:
                raise InvalidDocumentMultipart("Multipart header too large")

        def header_end() -> None:
            name = bytes(header_name).lower()
            if name in headers:
                raise InvalidDocumentMultipart("Repeated multipart header")
            headers[name] = bytes(header_value)
            header_name.clear()
            header_value.clear()

        def headers_finished() -> None:
            nonlocal current_name, current_is_file, file_seen, filename, declared_mime
            disposition, parameters = parse_options_header(headers.get(b"content-disposition", b""))
            if disposition.lower() != b"form-data" or b"name" not in parameters:
                raise InvalidDocumentMultipart("Invalid multipart disposition")
            try:
                current_name = parameters[b"name"].decode("utf-8")
                if b"filename" in parameters:
                    if current_name != "file" or file_seen:
                        raise InvalidDocumentMultipart("Expected one file")
                    file_seen = True
                    current_is_file = True
                    filename = parameters[b"filename"].decode("utf-8")
                    if b"content-type" in headers:
                        declared_mime = headers[b"content-type"].decode("latin-1")
                elif current_name not in allowed_fields or current_name in fields:
                    raise InvalidDocumentMultipart("Invalid or repeated multipart field")
            except UnicodeDecodeError as error:
                raise InvalidDocumentMultipart("Invalid multipart encoding") from error

        def part_data(data: bytes, start: int, end: int) -> None:
            nonlocal file_size
            chunk = data[start:end]
            if current_is_file:
                file_size += len(chunk)
                if file_size > MAX_UPLOAD_BYTES:
                    raise DocumentLimitExceeded("File exceeds the size limit")
                staged.write(chunk)
            else:
                field_data.extend(chunk)
                if len(field_data) > _MAX_FIELD:
                    raise InvalidDocumentMultipart("Multipart field too large")

        def part_end() -> None:
            if not current_is_file:
                try:
                    fields[current_name] = field_data.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise InvalidDocumentMultipart("Invalid multipart encoding") from error

        def end() -> None:
            nonlocal complete
            complete = True

        parser = MultipartParser(
            boundary,
            callbacks={
                "on_part_begin": part_begin,
                "on_header_field": header_field,
                "on_header_value": header_data,
                "on_header_end": header_end,
                "on_headers_finished": headers_finished,
                "on_part_data": part_data,
                "on_part_end": part_end,
                "on_end": end,
            },
        )
        total_size = 0
        try:
            async for data in request.stream():
                total_size += len(data)
                if total_size > MAX_UPLOAD_BYTES + _MAX_OVERHEAD:
                    raise DocumentLimitExceeded("Multipart request exceeds the size limit")
                for position in range(0, len(data), CHUNK_SIZE):
                    chunk = data[position : position + CHUNK_SIZE]
                    await _run_blocking(partial(parser.write, chunk))
            await _run_blocking(parser.finalize)
        except MultipartParseError as error:
            raise InvalidDocumentMultipart("Malformed multipart request") from error
        if not complete or not file_seen:
            raise InvalidDocumentMultipart("Incomplete multipart request")
        staged.seek(0)
        yield DocumentMultipart(staged, filename, declared_mime, fields)
