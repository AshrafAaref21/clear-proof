import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.exceptions import ClientError

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

from app.core.config import get_settings
from app.documents.validation import CHUNK_SIZE

_KEY_PATTERN = re.compile(r"^(temporary|objects)/[0-9a-f]{32}$")


class StorageError(Exception):
    pass


class StorageIntegrityError(StorageError):
    pass


def new_object_key(organization_id: UUID, *, temporary: bool) -> str:
    directory = "temporary" if temporary else "objects"
    return f"{organization_id}/{directory}/{uuid4().hex}"


def validate_object_key(organization_id: UUID, key: str) -> None:
    prefix = f"{organization_id}/"
    if not key.startswith(prefix) or not _KEY_PATTERN.fullmatch(key[len(prefix) :]):
        raise ValueError("Invalid organization-scoped object key")


def _validate_promotion_keys(organization_id: UUID, temporary_key: str, final_key: str) -> None:
    validate_object_key(organization_id, temporary_key)
    validate_object_key(organization_id, final_key)
    if not temporary_key.startswith(f"{organization_id}/temporary/") or not final_key.startswith(
        f"{organization_id}/objects/"
    ):
        raise ValueError("Invalid promotion keys")


class StorageBackend(Protocol):
    def put(self, organization_id: UUID, key: str, source: BinaryIO) -> None: ...

    def open(self, organization_id: UUID, key: str) -> BinaryIO: ...

    def delete(self, organization_id: UUID, key: str) -> None: ...

    def promote(
        self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
    ) -> None: ...

    def list_temporary(self, organization_id: UUID) -> Iterator[tuple[str, float]]: ...


def _check_hash(stream: BinaryIO, expected: str) -> None:
    digest = hashlib.sha256()
    while chunk := stream.read(CHUNK_SIZE):
        digest.update(chunk)
    if digest.hexdigest() != expected:
        raise StorageIntegrityError("Stored object checksum does not match")


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class LocalStorageBackend:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._root.chmod(0o700)

    def _path(self, organization_id: UUID, key: str) -> Path:
        validate_object_key(organization_id, key)
        organization_root = self._root / str(organization_id)
        if organization_root.is_symlink():
            raise ValueError("Organization storage directory must not be a symlink")
        raw_path = self._root / key
        if raw_path.is_symlink() or raw_path.parent.is_symlink():
            raise ValueError("Storage objects must not be symlinks")
        path = raw_path
        if not path.is_relative_to(organization_root):
            raise ValueError("Object key escapes storage root")
        return path

    def put(self, organization_id: UUID, key: str, source: BinaryIO) -> None:
        path = self._path(organization_id, key)
        organization_root = self._root / str(organization_id)
        organization_root.mkdir(mode=0o700, exist_ok=True)
        organization_root.chmod(0o700)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.parent.chmod(0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        target = os.fdopen(os.open(path, flags, 0o600), "wb")
        try:
            with target:
                while chunk := source.read(CHUNK_SIZE):
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            for directory in (
                self._root,
                self._root / str(organization_id),
                path.parent,
            ):
                _sync_directory(directory)
        except BaseException:
            path.unlink(missing_ok=True)
            raise

    def open(self, organization_id: UUID, key: str) -> BinaryIO:
        return self._path(organization_id, key).open("rb")

    def delete(self, organization_id: UUID, key: str) -> None:
        path = self._path(organization_id, key)
        path.unlink(missing_ok=True)
        if path.parent.exists():
            _sync_directory(path.parent)

    def promote(
        self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
    ) -> None:
        _validate_promotion_keys(organization_id, temporary_key, final_key)
        temporary_path = self._path(organization_id, temporary_key)
        final_path = self._path(organization_id, final_key)
        final_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        final_path.parent.chmod(0o700)
        if temporary_path.exists():
            with temporary_path.open("rb") as source:
                _check_hash(source, sha256)
            try:
                os.link(temporary_path, final_path)
                for directory in (
                    self._root,
                    self._root / str(organization_id),
                    final_path.parent,
                ):
                    _sync_directory(directory)
            except FileExistsError:
                pass
        with final_path.open("rb") as final:
            _check_hash(final, sha256)
        temporary_path.unlink(missing_ok=True)
        if temporary_path.parent.exists():
            _sync_directory(temporary_path.parent)

    def list_temporary(self, organization_id: UUID) -> Iterator[tuple[str, float]]:
        directory = self._root / str(organization_id) / "temporary"
        if not directory.exists():
            return
        for path in directory.iterdir():
            key = f"{organization_id}/temporary/{path.name}"
            if _KEY_PATTERN.fullmatch(f"temporary/{path.name}") and path.is_file():
                yield key, path.stat().st_mtime


class S3StorageBackend:
    def __init__(self, bucket: str, *, endpoint_url: str | None = None) -> None:
        if not bucket:
            raise ValueError("An S3 bucket is required")
        if endpoint_url is not None and urlsplit(endpoint_url).scheme != "https":
            raise ValueError("S3 storage requires an HTTPS endpoint")
        self._bucket = bucket
        self._client: S3Client = boto3.client("s3", endpoint_url=endpoint_url, use_ssl=True)

    def put(self, organization_id: UUID, key: str, source: BinaryIO) -> None:
        validate_object_key(organization_id, key)
        with tempfile.TemporaryFile(mode="w+b") as temporary_file:
            staged = cast(BinaryIO, temporary_file)
            while chunk := source.read(CHUNK_SIZE):
                staged.write(chunk)
            staged.seek(0)
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=staged,
                IfNoneMatch="*",
                ServerSideEncryption="AES256",
            )

    def open(self, organization_id: UUID, key: str) -> BinaryIO:
        validate_object_key(organization_id, key)
        return cast(BinaryIO, self._client.get_object(Bucket=self._bucket, Key=key)["Body"])

    def delete(self, organization_id: UUID, key: str) -> None:
        validate_object_key(organization_id, key)
        self._client.delete_object(Bucket=self._bucket, Key=key)

    def promote(
        self, organization_id: UUID, temporary_key: str, final_key: str, sha256: str
    ) -> None:
        _validate_promotion_keys(organization_id, temporary_key, final_key)
        try:
            with self.open(organization_id, final_key) as final:
                _check_hash(final, sha256)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") not in {
                "NoSuchKey",
                "404",
                "NotFound",
            }:
                raise
            with (
                self.open(organization_id, temporary_key) as temporary,
                tempfile.TemporaryFile(mode="w+b") as temporary_file,
            ):
                staged = cast(BinaryIO, temporary_file)
                while chunk := temporary.read(CHUNK_SIZE):
                    staged.write(chunk)
                staged.seek(0)
                _check_hash(staged, sha256)
                staged.seek(0)
                try:
                    self.put(organization_id, final_key, staged)
                except ClientError as put_error:
                    if put_error.response.get("Error", {}).get("Code") not in {
                        "PreconditionFailed",
                        "412",
                    }:
                        raise
                with self.open(organization_id, final_key) as final:
                    _check_hash(final, sha256)
        self.delete(organization_id, temporary_key)

    def list_temporary(self, organization_id: UUID) -> Iterator[tuple[str, float]]:
        prefix = f"{organization_id}/temporary/"
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            for entry in page.get("Contents", []):
                key = entry.get("Key", "")
                modified = entry.get("LastModified")
                if (
                    key.startswith(prefix)
                    and _KEY_PATTERN.fullmatch(key[len(str(organization_id)) + 1 :])
                    and modified is not None
                ):
                    yield key, modified.timestamp()


def get_storage_backend() -> StorageBackend:
    settings = get_settings()
    if settings.storage_backend == "s3":
        if not settings.storage_s3_bucket:
            raise ValueError("S3 storage requires a bucket")
        return S3StorageBackend(
            settings.storage_s3_bucket, endpoint_url=settings.storage_s3_endpoint
        )
    if settings.app_env == "prod":
        raise ValueError("Production requires private S3 storage")
    return LocalStorageBackend(settings.storage_local_root)
