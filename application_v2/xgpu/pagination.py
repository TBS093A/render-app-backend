"""One pagination contract for every list endpoint: ``?page=&limit=`` -> ``Page[T]``."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from fastapi import Query
from pydantic import BaseModel
from sqlalchemy.orm import Query as SqlQuery

T = TypeVar("T")

MAX_LIMIT = 100


class Page(BaseModel, Generic[T]):
    page: int
    limit: int
    total_count: int
    items: list[T]


@dataclass
class PageParams:
    page: int = Query(1, gt=0)
    limit: int = Query(10, gt=0, le=MAX_LIMIT)


def page_of(items: list, params: PageParams, present: Callable = lambda item: item) -> dict:
    """``Page`` of an in-memory list (e.g. storage keys)."""
    chunk = items[(params.page - 1) * params.limit : params.page * params.limit]
    return {"page": params.page, "limit": params.limit, "total_count": len(items), "items": [present(i) for i in chunk]}


def paginate(
    query: SqlQuery,
    params: PageParams,
    order_by,
    present: Callable = lambda item: item,
    *,
    present_batch: Callable[[list], list] | None = None,
) -> dict:
    total = query.count()
    items = query.order_by(order_by).offset((params.page - 1) * params.limit).limit(params.limit).all()
    presented = present_batch(items) if present_batch is not None else [present(i) for i in items]
    return {"page": params.page, "limit": params.limit, "total_count": total, "items": presented}
