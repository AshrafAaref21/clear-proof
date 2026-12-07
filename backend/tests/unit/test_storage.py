import hashlib
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from uuid import UUID, uuid4

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from app.integrations.storage import (
    LocalStorageBackend,
    S3StorageBackend,
    StorageIntegrityError,
    new_object_key,
)


def test_local_storage_scopes_and_idempotently_promotes(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path)
    organization_id = uuid4()
    temporary_key = new_object_key(organization_id, temporary=True)
    final_key = new_object_key(organization_id, temporary=False)
    data = b"private document"
    digest = hashlib.sha256(data).hexdigest()
    storage.put(organization_id, temporary_key, BytesIO(data))
    assert [key for key, _ in storage.list_temporary(organization_id)] == [temporary_key]
    storage.promote(organization_id, temporary_key, final_key, digest)
    storage.promote(organization_id, temporary_key, final_key, digest)
    with storage.open(organization_id, final_key) as stored:
        assert stored.read() == data
    assert list(storage.list_temporary(organization_id)) == []
    with pytest.raises(ValueError):
        storage.open(uuid4(), final_key)
    with pytest.raises(ValueError):
        storage.open(organization_id, f"{organization_id}/temporary/../../secret")
    with pytest.raises(ValueError):
        storage.promote(organization_id, final_key, final_key, digest)


def test_local_storage_does_not_replace_mismatched_final(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path)
    organization_id = uuid4()
    temporary_key = new_object_key(organization_id, temporary=True)
    final_key = new_object_key(organization_id, temporary=False)
    storage.put(organization_id, temporary_key, BytesIO(b"new"))
    storage.put(organization_id, final_key, BytesIO(b"old"))
    with pytest.raises(StorageIntegrityError):
        storage.promote(
            organization_id,
            temporary_key,
            final_key,
            hashlib.sha256(b"new").hexdigest(),
        )
    with storage.open(organization_id, temporary_key) as stored:
        assert stored.read() == b"new"


def test_local_storage_does_not_delete_existing_object_on_duplicate_put(
    tmp_path: Path,
) -> None:
    storage = LocalStorageBackend(tmp_path)
    organization_id = uuid4()
    key = new_object_key(organization_id, temporary=True)
    storage.put(organization_id, key, BytesIO(b"original"))
    with pytest.raises(FileExistsError):
        storage.put(organization_id, key, BytesIO(b"replacement"))
    with storage.open(organization_id, key) as stored:
        assert stored.read() == b"original"


def test_concurrent_first_writes_stay_inside_tenant_root(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path)

    def write(organization_id: UUID, key: str, barrier: threading.Barrier) -> None:
        barrier.wait(timeout=5)
        storage.put(organization_id, key, BytesIO(b"document"))

    with ThreadPoolExecutor(max_workers=2) as executor:
        for _ in range(100):
            organization_id = uuid4()
            keys = [new_object_key(organization_id, temporary=True) for _ in range(2)]
            barrier = threading.Barrier(2)
            futures = [executor.submit(write, organization_id, key, barrier) for key in keys]
            for future in futures:
                future.result(timeout=10)


@pytest.mark.skipif(os.name == "nt", reason="Windows symlinks may require elevated privileges")
def test_local_storage_rejects_tenant_directory_symlinks(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path)
    organization_a, organization_b = uuid4(), uuid4()
    key_b = new_object_key(organization_b, temporary=True)
    storage.put(organization_b, key_b, BytesIO(b"private"))
    organization_a_root = tmp_path / str(organization_a)
    organization_a_root.mkdir()
    (organization_a_root / "temporary").symlink_to(
        tmp_path / str(organization_b) / "temporary", target_is_directory=True
    )
    key_a = new_object_key(organization_a, temporary=True)
    with pytest.raises(ValueError, match="symlinks"):
        storage.put(organization_a, key_a, BytesIO(b"document"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are not available on Windows")
def test_local_storage_uses_private_permissions(tmp_path: Path) -> None:
    storage = LocalStorageBackend(tmp_path)
    organization_id = uuid4()
    key = new_object_key(organization_id, temporary=True)
    storage.put(organization_id, key, BytesIO(b"private"))
    assert stat.S_IMODE((tmp_path / key).stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / key).parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / str(organization_id)).stat().st_mode) == 0o700


def test_s3_promotion_is_encrypted_conditional_and_retryable(monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", uuid4().hex)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", uuid4().hex)
    client = boto3.client("s3", region_name="us-east-1")
    monkeypatch.setattr("app.integrations.storage.boto3.client", lambda *args, **kwargs: client)
    storage = S3StorageBackend("private-bucket", endpoint_url="https://s3.example.test")
    organization_id = uuid4()
    temporary_key = new_object_key(organization_id, temporary=True)
    final_key = new_object_key(organization_id, temporary=False)
    data = b"private document"
    digest = hashlib.sha256(data).hexdigest()
    get_temporary = {"Bucket": "private-bucket", "Key": temporary_key}
    get_final = {"Bucket": "private-bucket", "Key": final_key}

    with Stubber(client) as stub:
        stub.add_client_error(
            "get_object",
            service_error_code="NoSuchKey",
            http_status_code=404,
            expected_params=get_final,
        )
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(BytesIO(data), len(data))},
            get_temporary,
        )
        stub.add_response(
            "put_object",
            {},
            {
                **get_final,
                "Body": ANY,
                "IfNoneMatch": "*",
                "ServerSideEncryption": "AES256",
            },
        )
        stub.add_response(
            "get_object", {"Body": StreamingBody(BytesIO(data), len(data))}, get_final
        )
        stub.add_response("delete_object", {}, get_temporary)
        storage.promote(organization_id, temporary_key, final_key, digest)
        stub.add_response(
            "get_object", {"Body": StreamingBody(BytesIO(data), len(data))}, get_final
        )
        stub.add_response("delete_object", {}, get_temporary)
        storage.promote(organization_id, temporary_key, final_key, digest)
        stub.assert_no_pending_responses()


def test_s3_rejects_insecure_endpoint_and_cross_tenant_key(monkeypatch) -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        S3StorageBackend("private-bucket", endpoint_url="http://s3.example.test")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", uuid4().hex)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", uuid4().hex)
    client = boto3.client("s3", region_name="us-east-1")
    monkeypatch.setattr("app.integrations.storage.boto3.client", lambda *args, **kwargs: client)
    storage = S3StorageBackend("private-bucket")
    with pytest.raises(ValueError):
        storage.delete(uuid4(), new_object_key(uuid4(), temporary=True))
