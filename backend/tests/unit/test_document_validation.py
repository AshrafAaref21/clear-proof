import hashlib
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest
from pypdf import PdfWriter

from app.documents.validation import (
    CHUNK_SIZE,
    DOCX_MIME,
    MAX_UPLOAD_BYTES,
    PDF_MIME,
    DocumentLimitExceeded,
    MalformedDocument,
    UnsupportedFileType,
    validate_upload,
)

CONTENT_TYPES = b"""<?xml version="1.0"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Override PartName="/word/document.xml"
 ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>"""
RELATIONSHIPS = b"""<?xml version="1.0"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Target="word/document.xml"
 Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>
</Relationships>"""
DOCUMENT = b"""<?xml version="1.0"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>"""


def make_pdf(pages: int = 1, *, encrypted: bool = False) -> bytes:
    output = BytesIO()
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    if encrypted:
        writer.encrypt("password")
    writer.write(output)
    return output.getvalue()


def make_docx(
    *, filler_size: int = 0, document: bytes = DOCUMENT, compression: int = ZIP_STORED
) -> bytes:
    output = BytesIO()
    with ZipFile(output, "w", compression=compression) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.writestr("_rels/.rels", RELATIONSHIPS)
        archive.writestr("word/document.xml", document)
        archive.writestr("word/media/filler.bin", b"a" * filler_size)
    return output.getvalue()


def make_pdf_of_size(size: int) -> bytes:
    def create(filler_size: int) -> bytes:
        output = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_attachment("filler.bin", b"a" * filler_size)
        writer.write(output)
        return output.getvalue()

    filler_size = size - len(create(0))
    for _ in range(5):
        data = create(filler_size)
        if len(data) == size:
            return data
        filler_size += size - len(data)
    raise AssertionError("could not construct PDF of requested size")


class BoundedSource(BytesIO):
    def read(self, size: int = -1) -> bytes:
        assert 0 < size <= CHUNK_SIZE
        return super().read(size)


@pytest.mark.parametrize("mime", [None, "application/octet-stream", "application/pdf"])
def test_pdf_validates_and_streams(mime: str | None) -> None:
    data = make_pdf()
    with validate_upload(
        BoundedSource(data), filename=r"C:\private\scan.pdf", declared_mime=mime
    ) as upload:
        assert upload.original_filename == "scan.pdf"
        assert upload.content_type == PDF_MIME
        assert upload.byte_size == len(data)
        assert upload.sha256 == hashlib.sha256(data).hexdigest()
        assert upload.page_count == 1
        assert upload.file.read() == data
        staged = upload.file
    assert staged.closed


@pytest.mark.parametrize("mime", [None, "application/octet-stream", DOCX_MIME])
def test_docx_validates_without_page_count(mime: str | None) -> None:
    data = make_docx()
    with validate_upload(BoundedSource(data), filename="report.docx", declared_mime=mime) as upload:
        assert upload.content_type == DOCX_MIME
        assert upload.page_count is None
        assert upload.sha256 == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("extra", [0, 1])
def test_docx_expanded_size_limit_is_inclusive(monkeypatch, extra: int) -> None:
    from app.documents import validation

    base_size = len(CONTENT_TYPES) + len(RELATIONSHIPS) + len(DOCUMENT)
    monkeypatch.setattr(validation, "MAX_DOCX_EXPANDED_BYTES", base_size + 1024)
    data = make_docx(filler_size=1024 + extra, compression=ZIP_DEFLATED)
    if extra == 0:
        with validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME):
            pass
    else:
        with (
            pytest.raises(DocumentLimitExceeded, match="expanded size"),
            validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME),
        ):
            pass


def test_docx_expansion_limit_default_is_250_mib() -> None:
    from app.documents.validation import MAX_DOCX_EXPANDED_BYTES

    assert MAX_DOCX_EXPANDED_BYTES == 250 * 1024 * 1024


@pytest.mark.parametrize("extra", [0, 1])
def test_actual_250_mib_docx_expansion_boundary(extra: int) -> None:
    from app.documents.validation import MAX_DOCX_EXPANDED_BYTES

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", CONTENT_TYPES)
        archive.writestr("_rels/.rels", RELATIONSHIPS)
        archive.writestr("word/document.xml", DOCUMENT)
        remaining = (
            MAX_DOCX_EXPANDED_BYTES - len(CONTENT_TYPES) - len(RELATIONSHIPS) - len(DOCUMENT)
        )
        remaining += extra
        block = b"a" * CHUNK_SIZE
        with archive.open("word/media/filler.bin", "w") as filler:
            while remaining:
                chunk = block[: min(remaining, len(block))]
                filler.write(chunk)
                remaining -= len(chunk)
    data = output.getvalue()
    assert len(data) < MAX_UPLOAD_BYTES
    if extra == 0:
        with validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME):
            pass
    else:
        with (
            pytest.raises(DocumentLimitExceeded, match="expanded size"),
            validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME),
        ):
            pass


def test_docx_expansion_budget_counts_actual_bytes_across_entries(monkeypatch) -> None:
    from app.documents import validation

    monkeypatch.setattr(validation, "MAX_DOCX_EXPANDED_BYTES", 4)
    budget = validation._ExpandedSizeBudget()
    assert budget.read(BytesIO(b"ab")) == b"ab"
    assert budget.read(BytesIO(b"cd")) == b"cd"
    with pytest.raises(DocumentLimitExceeded):
        budget.read(BytesIO(b"e"))


def test_pdf_page_limit_and_scanned_pdf() -> None:
    with validate_upload(
        BytesIO(make_pdf(50)), filename="scan.pdf", declared_mime=PDF_MIME
    ) as upload:
        assert upload.page_count == 50
    with (
        pytest.raises(DocumentLimitExceeded),
        validate_upload(BytesIO(make_pdf(51)), filename="scan.pdf", declared_mime=PDF_MIME),
    ):
        pass


def test_size_boundary_is_inclusive() -> None:
    overhead = len(make_docx())
    for size, accepted in ((MAX_UPLOAD_BYTES, True), (MAX_UPLOAD_BYTES + 1, False)):
        data = make_docx(filler_size=size - overhead)
        assert len(data) == size
        if accepted:
            with validate_upload(
                BoundedSource(data), filename="large.docx", declared_mime=DOCX_MIME
            ) as upload:
                assert upload.byte_size == size
        else:
            with (
                pytest.raises(DocumentLimitExceeded),
                validate_upload(
                    BoundedSource(data), filename="large.docx", declared_mime=DOCX_MIME
                ),
            ):
                pass


@pytest.mark.parametrize("size", [MAX_UPLOAD_BYTES, MAX_UPLOAD_BYTES + 1])
def test_pdf_size_boundary(size: int) -> None:
    data = make_pdf_of_size(size)
    if size == MAX_UPLOAD_BYTES:
        with validate_upload(
            BoundedSource(data), filename="large.pdf", declared_mime=PDF_MIME
        ) as upload:
            assert upload.byte_size == size
    else:
        with (
            pytest.raises(DocumentLimitExceeded),
            validate_upload(BoundedSource(data), filename="large.pdf", declared_mime=PDF_MIME),
        ):
            pass


@pytest.mark.parametrize(
    ("filename", "mime", "data", "error"),
    [
        ("file.txt", None, b"anything", UnsupportedFileType),
        ("file.pdf", DOCX_MIME, make_pdf(), UnsupportedFileType),
        ("file.docx", PDF_MIME, make_docx(), UnsupportedFileType),
        ("file.pdf", PDF_MIME, make_docx(), UnsupportedFileType),
        ("file.docx", DOCX_MIME, make_pdf(), UnsupportedFileType),
        ("file.pdf", PDF_MIME, b"", MalformedDocument),
        ("file.docx", DOCX_MIME, b"", MalformedDocument),
        ("file.pdf", PDF_MIME, b"%PDF-1.7\ntruncated", MalformedDocument),
        ("file.docx", DOCX_MIME, b"PK\x03\x04truncated", MalformedDocument),
        ("file.pdf", PDF_MIME, make_pdf(encrypted=True), MalformedDocument),
        (
            "file.docx",
            DOCX_MIME,
            b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1data",
            MalformedDocument,
        ),
        ("file.docx", DOCX_MIME, make_docx(document=b"<broken>"), MalformedDocument),
        (
            "file.docx",
            DOCX_MIME,
            make_docx(document=b'<!DOCTYPE x [<!ENTITY x "a">]><x/>'),
            MalformedDocument,
        ),
        ("file.docx", DOCX_MIME, make_docx(document=b"<document/>"), MalformedDocument),
    ],
)
def test_file_rejections(
    filename: str, mime: str | None, data: bytes, error: type[Exception]
) -> None:
    with (
        pytest.raises(error),
        validate_upload(BytesIO(data), filename=filename, declared_mime=mime),
    ):
        pass


def test_arbitrary_zip_is_not_docx() -> None:
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr("file.txt", "not a document")
    with (
        pytest.raises(UnsupportedFileType),
        validate_upload(BytesIO(output.getvalue()), filename="file.docx", declared_mime=None),
    ):
        pass


@pytest.mark.parametrize(
    "invalid_part", ["content_type", "relationship", "extra_xml", "missing_part"]
)
def test_docx_rejects_invalid_package_parts(invalid_part: str) -> None:
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            (
                CONTENT_TYPES.replace(b".main+xml", b".invalid")
                if invalid_part == "content_type"
                else CONTENT_TYPES
            ),
        )
        archive.writestr(
            "_rels/.rels",
            (
                RELATIONSHIPS.replace(b"word/document.xml", b"other.xml")
                if invalid_part == "relationship"
                else RELATIONSHIPS
            ),
        )
        if invalid_part != "missing_part":
            archive.writestr("word/document.xml", DOCUMENT)
        if invalid_part == "extra_xml":
            archive.writestr("word/styles.xml", b"<broken>")
    with (
        pytest.raises(MalformedDocument),
        validate_upload(BytesIO(output.getvalue()), filename="file.docx", declared_mime=None),
    ):
        pass


def test_docx_rejects_corrupted_zip_entry() -> None:
    data = make_docx(filler_size=16).replace(b"a" * 16, b"b" + b"a" * 15, 1)
    with (
        pytest.raises(MalformedDocument),
        validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME),
    ):
        pass


def test_docx_rejects_encrypted_zip_entries() -> None:
    data = bytearray(make_docx())
    central_header = data.index(b"PK\x01\x02")
    data[central_header + 8] |= 1
    with (
        pytest.raises(MalformedDocument),
        validate_upload(BytesIO(data), filename="file.docx", declared_mime=DOCX_MIME),
    ):
        pass


def test_error_categories_have_approved_http_statuses() -> None:
    assert UnsupportedFileType.status_code == 415
    assert MalformedDocument.status_code == 422
    assert DocumentLimitExceeded.status_code == 413


def test_long_and_unsafe_filename_remains_bounded_and_keeps_extension() -> None:
    filename = "dir/" + "a" * 270 + "\r\n.pdf"
    with validate_upload(BytesIO(make_pdf()), filename=filename, declared_mime=None) as upload:
        assert len(upload.original_filename) == 255
        assert upload.original_filename.endswith(".pdf")
        assert "\r" not in upload.original_filename and "\n" not in upload.original_filename


def test_temporary_file_is_closed_on_validation_failure_and_source_error(
    monkeypatch,
) -> None:
    from app.documents import validation

    temporary_file = validation.tempfile.TemporaryFile
    staged_files = []

    def track_temporary_file(*args, **kwargs):
        staged = temporary_file(*args, **kwargs)
        staged_files.append(staged)
        return staged

    monkeypatch.setattr(validation.tempfile, "TemporaryFile", track_temporary_file)
    with (
        pytest.raises(MalformedDocument),
        validate_upload(BytesIO(b"%PDF-invalid"), filename="file.pdf", declared_mime=None),
    ):
        pass

    class BrokenSource(BytesIO):
        def read(self, size: int = -1) -> bytes:
            raise OSError("disconnected")

    with (
        pytest.raises(OSError),
        validate_upload(BrokenSource(), filename="file.pdf", declared_mime=None),
    ):
        pass
    assert len(staged_files) == 2
    assert all(staged.closed for staged in staged_files)
