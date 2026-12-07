from uuid import uuid4

from app.services.document_intake import (
    DuplicateDocumentConflict,
    DuplicateVersionReference,
    UploadReceipt,
)


def test_upload_response_does_not_change_with_storage_finalization() -> None:
    document_id, version_id, outbox_id = uuid4(), uuid4(), uuid4()
    pending = UploadReceipt(document_id, version_id, outbox_id, finalized=False)
    finalized = UploadReceipt(document_id, version_id, outbox_id, finalized=True)
    assert (
        pending.response_body()
        == finalized.response_body()
        == {
            "document_id": str(document_id),
            "version_id": str(version_id),
            "status": "uploaded",
        }
    )


def test_duplicate_conflict_provides_confirmation_and_references() -> None:
    reference = DuplicateVersionReference(document_id=uuid4(), version_id=uuid4())
    conflict = DuplicateDocumentConflict([reference])
    assert conflict.confirm_duplicate is True
    assert conflict.duplicates == [reference]
