"""Where durable files live: a local directory or an S3 (or S3-compatible) bucket.

Corvo always works on local files; a Storage is the durable copy behind them.
Locally that's nothing extra (no `[storage]` set). On Lambda, where the disk is
scratch, it's S3:

- `courses/<course>/state.db`: downloaded before a run, uploaded after it.
- `courses/<course>/out/<lesson id>/<file>` and `courses/<course>/out/manifest.json`:
  each rendered lesson, uploaded as soon as it's rendered.
- `tts/<provider>/<hash>.wav`: the content-addressed clip cache, shared by every course.

Keys are always '/'-separated and relative to the storage root (the bucket prefix).
"""

from __future__ import annotations

import mimetypes
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .config import StorageConfig

CONTENT_TYPES = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".xml": "application/rss+xml; charset=utf-8",
    ".pdf": "application/pdf",
    ".apkg": "application/octet-stream",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
    ".db": "application/vnd.sqlite3",
}


class StorageError(RuntimeError):
    pass


# S3 error codes that mean "these credentials can't do that", not "something broke".
_CREDENTIAL_ERRORS = {
    "403",  # HEAD has no body, so no code: just the status
    "AccessDenied",
    "AllAccessDisabled",
    "ExpiredToken",
    "InvalidAccessKeyId",
    "InvalidToken",
    "SignatureDoesNotMatch",
}


def content_type(name: str) -> str:
    suffix = Path(name).suffix
    return CONTENT_TYPES.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


class Storage(Protocol):
    def get(self, key: str) -> bytes | None:
        """The object's bytes, or None if there's no such key."""
        ...

    def put(self, key: str, data: bytes) -> None: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None:
        """Remove the object; no error if it's not there."""
        ...

    def keys(self, prefix: str = "") -> list[str]:
        """Every key starting with `prefix`, sorted."""
        ...


class LocalStorage:
    """A directory tree; keys are relative paths."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise StorageError(f"key escapes the storage root: {key!r}")
        return path

    def get(self, key: str) -> bytes | None:
        path = self._path(key)
        return path.read_bytes() if path.is_file() else None

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def keys(self, prefix: str = "") -> list[str]:
        if not self.root.exists():
            return []
        found = (p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file())
        return sorted(k for k in found if k.startswith(prefix) and not k.endswith(".tmp"))


class ReadOnlyStorage:
    """Another storage, read through; writes are kept here only, never sent (for
    what-if reports that would otherwise rebuild a derived file in place)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.written: dict[str, bytes | None] = {}

    def get(self, key: str) -> bytes | None:
        return self.written[key] if key in self.written else self.inner.get(key)

    def put(self, key: str, data: bytes) -> None:
        self.written[key] = data

    def exists(self, key: str) -> bool:
        return self.written.get(key) is not None if key in self.written else self.inner.exists(key)

    def delete(self, key: str) -> None:
        self.written[key] = None

    def keys(self, prefix: str = "") -> list[str]:
        keys = set(self.inner.keys(prefix)) | {k for k in self.written if k.startswith(prefix)}
        return sorted(k for k in keys if self.written.get(k, b"") is not None)


class S3Storage:
    """An S3 bucket under an optional key prefix (also R2, MinIO via endpoint_url)."""

    def __init__(self, bucket: str, prefix: str = "", client: Any | None = None, **client_args):
        if client is None:
            try:
                import boto3
            except ImportError:
                raise StorageError("Install the aws extra: uv sync --extra aws") from None
            client = boto3.client("s3", **{k: v for k, v in client_args.items() if v})
        self.s3: Any = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def _refused(self, e: Exception, action: str, key: str) -> Exception:
        """A clear StorageError for credential problems (wrong AWS profile and the like),
        else `e` unchanged."""
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
        if code not in _CREDENTIAL_ERRORS:
            return e
        import os

        who = os.environ.get("AWS_PROFILE") or "the default AWS credentials"
        if os.environ.get("AWS_PROFILE"):
            who = f"AWS_PROFILE={who}"
        return StorageError(
            f"{code}: {action} s3://{self.bucket}/{self._key(key)} as {who}. This course's "
            'storage needs an operator\'s credentials (README: "run these as an operator", '
            "e.g. AWS_PROFILE=<your profile>)."
        )

    def get(self, key: str) -> bytes | None:
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=self._key(key))
        except self.s3.exceptions.NoSuchKey:
            return None
        except Exception as e:
            raise self._refused(e, "reading", key) from e
        return obj["Body"].read()

    def put(self, key: str, data: bytes) -> None:
        try:
            self.s3.put_object(
                Bucket=self.bucket, Key=self._key(key), Body=data, ContentType=content_type(key)
            )
        except Exception as e:
            raise self._refused(e, "writing", key) from e

    def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._key(key))
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return False
            raise self._refused(e, "checking", key) from e
        return True

    def delete(self, key: str) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=self._key(key))

    def presigned_url(self, key: str, seconds: int = 3600) -> str:
        """A GET link to the object that works for `seconds` without credentials (for
        files bigger than a Lambda reply may be, e.g. a lesson's MP3)."""
        return self.s3.generate_presigned_url(
            "get_object", Params={"Bucket": self.bucket, "Key": self._key(key)}, ExpiresIn=seconds
        )

    def keys(self, prefix: str = "") -> list[str]:
        strip = len(self.prefix) + 1 if self.prefix else 0
        found = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=self._key(prefix)
        ):
            found += [obj["Key"][strip:] for obj in page.get("Contents", [])]
        return sorted(found)


def open_storage(url: str, *, client: Any | None = None, **client_args) -> Storage:
    """`s3://bucket/prefix` or a local directory path (optionally `file://...`)."""
    if url.startswith("s3://"):
        bucket, _, prefix = url[len("s3://") :].partition("/")
        if not bucket:
            raise StorageError(f"no bucket in {url!r}")
        return S3Storage(bucket, prefix, client=client, **client_args)
    return LocalStorage(Path(url.removeprefix("file://")))


def make_storage(cfg: StorageConfig, client: Any | None = None) -> Storage | None:
    """The configured durable store, or None when everything stays local."""
    if not cfg.url:
        return None
    return open_storage(
        cfg.url, client=client, endpoint_url=cfg.endpoint_url, region_name=cfg.region
    )


# -- helpers over a Storage --------------------------------------------------------


def download(store: Storage, key: str, path: Path) -> bool:
    """Copy `key` to `path`; False (and `path` untouched) if the key doesn't exist."""
    data = store.get(key)
    if data is None:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


def upload(store: Storage, path: Path, key: str) -> None:
    store.put(key, path.read_bytes())


def upload_tree(store: Storage, folder: Path, prefix: str) -> list[str]:
    """Upload every file under `folder` to `prefix/<relative path>`. Returns the keys."""
    keys = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        key = f"{prefix.rstrip('/')}/{path.relative_to(folder).as_posix()}"
        upload(store, path, key)
        keys.append(key)
    return keys


def download_tree(store: Storage, prefix: str, folder: Path) -> list[Path]:
    """Download every key under `prefix/` into `folder`, keeping relative paths."""
    prefix = prefix.rstrip("/") + "/"
    paths = []
    for key in store.keys(prefix):
        path = folder / key[len(prefix) :]
        download(store, key, path)
        paths.append(path)
    return paths


def copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
