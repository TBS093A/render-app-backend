"""Object storage port. Files never pass through the backend: it hands out presigned URLs. The one
exception is result verification, which reads small samples (a frame) to compare them.

Keys are paths inside one bucket (``XGPU_STORAGE_BUCKET``), e.g. ``{user_id}/3d_models/...``.
The storage credentials stay on the server; clients only ever receive signed URLs.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol


class Storage(Protocol):
    def ensure_bucket(self) -> None:
        """Create the bucket when missing (called once at startup)."""

    def presign_get(self, key: str) -> str:
        """URL to download one object."""

    def presign_put(self, key: str) -> str:
        """URL to upload exactly one object (HTTP PUT)."""

    def presign_post(self, prefix: str) -> dict:
        """Form upload policy for any object under ``prefix``: {"url": str, "fields": dict}."""

    def list(self, prefix: str) -> list[str]:
        """Keys of the objects under ``prefix``, sorted."""

    def sizes(self, prefix: str) -> dict[str, int]:
        """Size in bytes of every object under ``prefix``, by key."""

    def delete_prefix(self, prefix: str) -> None:
        """Remove every object under ``prefix``."""

    def read(self, key: str, max_bytes: int) -> bytes:
        """Content of one small object; raises when it is missing or larger than ``max_bytes``."""

    def put_bytes(self, key: str, data: bytes) -> str | None:
        """Write a small object (e.g. manifest JSON) and return its version/etag if supported."""

    def copy(self, src_key: str, dst_key: str) -> str | None:
        """Server-side copy ``src_key`` -> ``dst_key`` (for immutable publishing); returns version/etag."""

    def sha256(self, key: str) -> str:
        """SHA-256 hex digest of the stored object at ``key``."""

    def ping(self) -> None:
        """Verify storage reachability without mutating state."""


class FakeStorage:
    """In-memory storage for tests and local runs without MinIO (URLs are not reachable)."""

    def __init__(self, base_url: str = "http://storage.invalid", bucket: str = "xgpu") -> None:
        self.base_url = base_url.rstrip("/")
        self.bucket = bucket
        self.objects: set[str] = set()
        self.contents: dict[str, bytes] = {}
        self.versions: dict[str, int] = {}

    def ensure_bucket(self) -> None:
        pass

    def put(self, key: str, data: bytes = b"") -> None:
        """Simulate a client upload."""
        self.objects.add(key)
        self.contents[key] = data
        self.versions[key] = self.versions.get(key, 0) + 1

    def put_bytes(self, key: str, data: bytes) -> str | None:
        self.put(key, data)
        return f"v{self.versions[key]}"

    def copy(self, src_key: str, dst_key: str) -> str | None:
        if src_key not in self.objects:
            raise FileNotFoundError(src_key)
        return self.put_bytes(dst_key, self.contents.get(src_key, b""))

    def sha256(self, key: str) -> str:
        import hashlib

        if key not in self.objects:
            raise FileNotFoundError(key)
        return hashlib.sha256(self.contents.get(key, b"")).hexdigest()

    def read(self, key: str, max_bytes: int) -> bytes:
        if key not in self.objects:
            raise FileNotFoundError(key)
        data = self.contents.get(key, b"")
        if len(data) > max_bytes:
            raise ValueError(f"{key} is larger than {max_bytes} bytes")
        return data

    def presign_get(self, key: str) -> str:
        return f"{self.base_url}/{self.bucket}/{key}?signature=fake"

    def presign_put(self, key: str) -> str:
        return f"{self.base_url}/{self.bucket}/{key}?signature=fake&method=PUT"

    def presign_post(self, prefix: str) -> dict:
        return {"url": f"{self.base_url}/{self.bucket}", "fields": {"key": prefix + "${filename}", "policy": "fake"}}

    def list(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))

    def sizes(self, prefix: str) -> dict[str, int]:
        return {key: len(self.contents.get(key, b"")) for key in self.list(prefix)}

    def delete_prefix(self, prefix: str) -> None:
        for key in list(self.objects):
            if key.startswith(prefix):
                self.objects.discard(key)
                self.contents.pop(key, None)

    def ping(self) -> None:
        return None


class MinioStorage:
    """``endpoint`` is where the backend talks to storage; ``public_endpoint`` (default: the same)
    is the address signed into URLs for browsers and nodes. Signing is offline (fixed region), so
    the backend never needs to reach the public address itself."""

    def __init__(
        self,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        secure: bool,
        expires_seconds: int,
        *,
        public_endpoint: str | None = None,
        public_secure: bool | None = None,
        region: str = "us-east-1",
    ) -> None:
        from minio import Minio

        public_secure = secure if public_secure is None else public_secure
        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure, region=region)
        self._signer = Minio(
            public_endpoint or endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=public_secure,
            region=region,
        )
        self._bucket = bucket
        self._public_base = f"{'https' if public_secure else 'http'}://{public_endpoint or endpoint}"
        self._expires = timedelta(seconds=expires_seconds)

    def ensure_bucket(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)

    def presign_get(self, key: str) -> str:
        return self._signer.presigned_get_object(self._bucket, key, expires=self._expires)

    def presign_put(self, key: str) -> str:
        return self._signer.presigned_put_object(self._bucket, key, expires=self._expires)

    def presign_post(self, prefix: str) -> dict:
        from minio.datatypes import PostPolicy

        policy = PostPolicy(self._bucket, datetime.utcnow() + self._expires)
        policy.add_starts_with_condition("key", prefix)
        fields = self._signer.presigned_post_policy(policy)
        return {"url": f"{self._public_base}/{self._bucket}", "fields": fields}

    def list(self, prefix: str) -> list[str]:
        return sorted(obj.object_name for obj in self._client.list_objects(self._bucket, prefix=prefix, recursive=True))

    def sizes(self, prefix: str) -> dict[str, int]:
        objects = self._client.list_objects(self._bucket, prefix=prefix, recursive=True)
        return {obj.object_name: obj.size for obj in objects}

    def read(self, key: str, max_bytes: int) -> bytes:
        size = self._client.stat_object(self._bucket, key).size
        if size > max_bytes:
            raise ValueError(f"{key} is larger than {max_bytes} bytes")
        response = self._client.get_object(self._bucket, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    def put_bytes(self, key: str, data: bytes) -> str | None:
        import io

        result = self._client.put_object(self._bucket, key, io.BytesIO(data), length=len(data))
        return getattr(result, "version_id", None) or getattr(result, "etag", None)

    def copy(self, src_key: str, dst_key: str) -> str | None:
        from minio.commonconfig import CopySource

        result = self._client.copy_object(self._bucket, dst_key, CopySource(self._bucket, src_key))
        return getattr(result, "version_id", None) or getattr(result, "etag", None)

    def sha256(self, key: str) -> str:
        import hashlib

        digest = hashlib.sha256()
        response = self._client.get_object(self._bucket, key)
        try:
            for chunk in response.stream(65_536):
                digest.update(chunk)
        finally:
            response.close()
            response.release_conn()
        return digest.hexdigest()

    def delete_prefix(self, prefix: str) -> None:
        from minio.deleteobjects import DeleteObject

        errors = self._client.remove_objects(self._bucket, [DeleteObject(key) for key in self.list(prefix)])
        for error in errors:  # remove_objects is lazy: iterating performs the deletion
            raise RuntimeError(f"Could not delete {error.name}: {error.message}")

    def ping(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            raise RuntimeError(f"Storage bucket {self._bucket!r} does not exist")


def build_storage(settings) -> Storage:
    if settings.storage_backend == "fake" or not settings.minio_url:
        return FakeStorage(bucket=settings.storage_bucket)
    if settings.storage_backend == "minio":
        return MinioStorage(
            settings.minio_url,
            settings.minio_admin_access_key or "",
            settings.minio_admin_secret_key or "",
            settings.storage_bucket,
            settings.minio_secure,
            settings.presign_seconds,
            public_endpoint=settings.minio_public_url,
            public_secure=settings.minio_public_secure,
            region=settings.minio_region,
        )
    raise ValueError(f"Unknown XGPU_STORAGE_BACKEND: {settings.storage_backend}")
