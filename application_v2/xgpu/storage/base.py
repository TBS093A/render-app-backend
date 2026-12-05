"""Object storage port. Files never pass through the backend: it hands out presigned URLs.

Keys are paths inside one bucket (``XGPU_STORAGE_BUCKET``), e.g. ``{user_id}/3d_models/...``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol


class Storage(Protocol):
    def presign_get(self, key: str) -> str:
        """URL to download one object."""

    def presign_post(self, prefix: str) -> dict:
        """Form upload policy for any object under ``prefix``: {"url": str, "fields": dict}."""


class FakeStorage:
    """Deterministic storage for tests and local runs without MinIO."""

    def __init__(self, base_url: str = "http://storage.invalid", bucket: str = "xgpu") -> None:
        self.base_url = base_url.rstrip("/")
        self.bucket = bucket

    def presign_get(self, key: str) -> str:
        return f"{self.base_url}/{self.bucket}/{key}?signature=fake"

    def presign_post(self, prefix: str) -> dict:
        return {"url": f"{self.base_url}/{self.bucket}", "fields": {"key": prefix + "${filename}", "policy": "fake"}}


class MinioStorage:
    def __init__(
        self, endpoint: str, access_key: str, secret_key: str, bucket: str, secure: bool, expires_seconds: int
    ) -> None:
        from minio import Minio

        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)
        self._bucket = bucket
        self._endpoint = endpoint
        self._scheme = "https" if secure else "http"
        self._expires = timedelta(seconds=expires_seconds)

    def ensure_bucket(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)

    def presign_get(self, key: str) -> str:
        return self._client.presigned_get_object(self._bucket, key, expires=self._expires)

    def presign_post(self, prefix: str) -> dict:
        from minio.datatypes import PostPolicy

        policy = PostPolicy(self._bucket, datetime.utcnow() + self._expires)
        policy.add_starts_with_condition("key", prefix)
        fields = self._client.presigned_post_policy(policy)
        return {"url": f"{self._scheme}://{self._endpoint}/{self._bucket}", "fields": fields}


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
        )
    raise ValueError(f"Unknown XGPU_STORAGE_BACKEND: {settings.storage_backend}")
