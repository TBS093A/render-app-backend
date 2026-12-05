"""Listing the files under a storage prefix as a page of names with download links (job outputs,
dataset files)."""

from __future__ import annotations

from fastapi import Query
from pydantic import BaseModel

from xgpu.pagination import PageParams, page_of
from xgpu.storage.base import Storage


class FileSchema(BaseModel):
    name: str  # path under the listed prefix, e.g. "labels/coco_000000_000024.json"
    url: str  # presigned download link


def folder_query() -> str:
    """``?folder=`` parameter: a relative folder such as ``labels/`` (no ``..``, no leading ``/``)."""
    return Query(default="", max_length=200, pattern=r"^([A-Za-z0-9_-][A-Za-z0-9_.-]*/)*$")


def file_page(storage: Storage, prefix: str, folder: str, params: PageParams) -> dict:
    """Files under ``prefix + folder`` in name order, each named relative to ``prefix``."""
    return page_of(
        storage.list(prefix + folder),
        params,
        lambda key: {"name": key[len(prefix) :], "url": storage.presign_get(key)},
    )
