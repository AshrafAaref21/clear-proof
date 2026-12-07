import hashlib
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import IO, BinaryIO, cast
from xml.parsers import expat
from zipfile import BadZipFile, ZipFile, is_zipfile

from pypdf import PdfReader
from pypdf.errors import PdfReadError

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_DOCX_EXPANDED_BYTES = 250 * 1024 * 1024
MAX_PDF_PAGES = 50
CHUNK_SIZE = 64 * 1024
PDF_MIME = "application/pdf"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
GENERIC_MIME = "application/octet-stream"
CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
RELATIONSHIPS_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


class UploadValidationError(ValueError):
    status_code: int


class UnsupportedFileType(UploadValidationError):
    status_code = 415


class MalformedDocument(UploadValidationError):
    status_code = 422


class DocumentLimitExceeded(UploadValidationError):
    status_code = 413


@dataclass(frozen=True, slots=True)
class ValidatedUpload:
    file: BinaryIO
    original_filename: str
    content_type: str
    byte_size: int
    sha256: str
    page_count: int | None


def _sanitize_filename(filename: str) -> str:
    basename = PurePosixPath(filename.replace("\\", "/")).name
    basename = re.sub(r"[\x00-\x1f\x7f]", "_", basename).strip()
    extension = PurePosixPath(basename).suffix.lower()
    if extension not in {".pdf", ".docx"}:
        raise UnsupportedFileType("Unsupported filename extension")
    if len(basename) > 255:
        return basename[: 255 - len(extension)] + basename[-len(extension) :]
    return basename


def _validate_pdf(file: BinaryIO) -> int:
    try:
        file.seek(0)
        reader = PdfReader(file, strict=True)
        if reader.is_encrypted:
            raise MalformedDocument("Encrypted PDFs are not supported")
        page_count = len(reader.pages)
        if page_count == 0:
            raise MalformedDocument("PDF has no pages")
        if page_count > MAX_PDF_PAGES:
            raise DocumentLimitExceeded("PDF exceeds the page limit")
        return page_count
    except UploadValidationError:
        raise
    except (
        PdfReadError,
        ValueError,
        EOFError,
        OSError,
        RecursionError,
        KeyError,
    ) as error:
        raise MalformedDocument("PDF is unreadable") from error


def _reject_xml_declaration(*args: object) -> None:
    raise MalformedDocument("DOCX contains a prohibited XML declaration")


@dataclass(slots=True)
class _ExpandedSizeBudget:
    total: int = 0

    def read(self, part: IO[bytes]) -> bytes:
        remaining = MAX_DOCX_EXPANDED_BYTES - self.total
        chunk = part.read(min(CHUNK_SIZE, remaining + 1))
        self.total += len(chunk)
        if self.total > MAX_DOCX_EXPANDED_BYTES:
            raise DocumentLimitExceeded("DOCX exceeds the expanded size limit")
        return chunk


def _validate_docx_xml(part: IO[bytes], filename: str, budget: _ExpandedSizeBudget) -> None:
    required_roots = {
        "[Content_Types].xml": {f"{CONTENT_TYPES_NS} Types"},
        "_rels/.rels": {f"{RELATIONSHIPS_NS} Relationships"},
        "word/document.xml": {
            "http://schemas.openxmlformats.org/wordprocessingml/2006/main document",
            "http://purl.oclc.org/ooxml/wordprocessingml/main document",
        },
    }
    office_relationships = {
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
        "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
    }
    root: list[str] = []
    declared_main_part = False

    def handle_element(name: str, attributes: dict[str, str]) -> None:
        nonlocal declared_main_part
        if not root:
            root.append(name)
        if (
            filename == "[Content_Types].xml"
            and name == f"{CONTENT_TYPES_NS} Override"
            and attributes.get("PartName") == "/word/document.xml"
            and attributes.get("ContentType") == f"{DOCX_MIME}.main+xml"
        ) or (
            filename == "_rels/.rels"
            and name == f"{RELATIONSHIPS_NS} Relationship"
            and attributes.get("Type") in office_relationships
            and attributes.get("Target", "").lstrip("/") == "word/document.xml"
            and attributes.get("TargetMode", "Internal") == "Internal"
        ):
            declared_main_part = True

    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartElementHandler = handle_element
    parser.StartDoctypeDeclHandler = _reject_xml_declaration
    parser.EntityDeclHandler = _reject_xml_declaration
    while chunk := budget.read(part):
        parser.Parse(chunk, False)
    parser.Parse(b"", True)
    expected_roots = required_roots.get(filename)
    if expected_roots is not None and (not root or root[0] not in expected_roots):
        raise MalformedDocument("DOCX has an invalid required part")
    if filename in {"[Content_Types].xml", "_rels/.rels"} and not declared_main_part:
        raise MalformedDocument("DOCX does not declare its main document")


def _validate_docx(file: BinaryIO) -> None:
    required_parts = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
    try:
        file.seek(0)
        with ZipFile(file) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)):
                raise MalformedDocument("DOCX contains duplicate ZIP entries")
            if not required_parts.issubset(names):
                if not required_parts.intersection(names):
                    raise UnsupportedFileType("ZIP is not a DOCX package")
                raise MalformedDocument("DOCX is missing required parts")
            if sum(entry.file_size for entry in entries) > MAX_DOCX_EXPANDED_BYTES:
                raise DocumentLimitExceeded("DOCX exceeds the expanded size limit")
            budget = _ExpandedSizeBudget()
            for entry in entries:
                if entry.flag_bits & 1:
                    raise MalformedDocument("Encrypted DOCX is not supported")
                if entry.is_dir():
                    continue
                with archive.open(entry) as part:
                    if entry.filename.endswith((".xml", ".rels")):
                        _validate_docx_xml(part, entry.filename, budget)
                    else:
                        while budget.read(part):
                            pass
    except UploadValidationError:
        raise
    except (
        BadZipFile,
        expat.ExpatError,
        EOFError,
        OSError,
        RuntimeError,
        ValueError,
    ) as error:
        raise MalformedDocument("DOCX is unreadable") from error


@contextmanager
def validate_upload(
    source: BinaryIO, *, filename: str, declared_mime: str | None
) -> Iterator[ValidatedUpload]:
    original_filename = _sanitize_filename(filename)
    extension = PurePosixPath(original_filename).suffix.lower()
    content_type = PDF_MIME if extension == ".pdf" else DOCX_MIME
    mime = declared_mime.partition(";")[0].strip().lower() if declared_mime else ""
    if mime and mime not in {content_type, GENERIC_MIME}:
        raise UnsupportedFileType("Declared MIME does not match the filename")

    with tempfile.TemporaryFile(mode="w+b") as temporary_file:
        staged = cast(BinaryIO, temporary_file)
        digest = hashlib.sha256()
        byte_size = 0
        while chunk := source.read(CHUNK_SIZE):
            byte_size += len(chunk)
            if byte_size > MAX_UPLOAD_BYTES:
                raise DocumentLimitExceeded("File exceeds the size limit")
            digest.update(chunk)
            staged.write(chunk)
        if byte_size == 0:
            raise MalformedDocument("File is empty")
        staged.seek(0)
        signature = staged.read(8)
        staged.seek(0)
        if extension == ".pdf":
            if not signature.startswith(b"%PDF-"):
                raise UnsupportedFileType("File signature does not match PDF")
            page_count = _validate_pdf(staged)
        else:
            if signature == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
                raise MalformedDocument("Encrypted DOCX is not supported")
            if not is_zipfile(staged):
                if signature.startswith(b"PK"):
                    raise MalformedDocument("DOCX is unreadable")
                raise UnsupportedFileType("File signature does not match DOCX")
            page_count = None
            _validate_docx(staged)
        staged.seek(0)
        yield ValidatedUpload(
            file=staged,
            original_filename=original_filename,
            content_type=content_type,
            byte_size=byte_size,
            sha256=digest.hexdigest(),
            page_count=page_count,
        )
