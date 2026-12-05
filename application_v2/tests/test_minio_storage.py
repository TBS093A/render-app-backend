"""Presigned URLs carry the public storage address, signed offline (no request to it)."""

from urllib.parse import urlparse

from xgpu.storage.base import MinioStorage


def storage(**public) -> MinioStorage:
    return MinioStorage("minio:9000", "key", "secret", "xgpu", False, 600, **public)


def test_urls_use_the_internal_endpoint_by_default():
    url = urlparse(storage().presign_get("1/renders/a.png"))
    assert (url.scheme, url.netloc, url.path) == ("http", "minio:9000", "/xgpu/1/renders/a.png")


def test_public_endpoint_is_signed_into_every_url_without_contacting_it():
    s = storage(public_endpoint="files.example.com", public_secure=True)
    for url in (s.presign_get("k"), s.presign_put("k"), s.presign_post("p/")["url"]):
        assert urlparse(url).netloc == "files.example.com" and url.startswith("https://")
    assert "X-Amz-Signature" in s.presign_put("k")
