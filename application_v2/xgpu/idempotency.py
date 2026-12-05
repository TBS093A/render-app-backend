"""``Idempotency-Key`` handling shared by the submit endpoints (jobs, pipelines).

A retried request (e.g. after a dropped connection) with the same key returns what the first one
created, with status 200 instead of 201, also when the two requests race each other.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from fastapi import HTTPException, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from xgpu.workloads.base import WorkloadError

T = TypeVar("T")


def submit_once(
    db: Session,
    response: Response,
    key: str | None,
    find: Callable[[str], T | None],
    create: Callable[[], T],
) -> T:
    if key and (existing := find(key)) is not None:
        response.status_code = 200
        return existing
    try:
        created = create()
        db.commit()
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except IntegrityError:
        db.rollback()  # a concurrent request with the same key committed first
        existing = find(key) if key else None
        if existing is None:
            raise
        response.status_code = 200
        return existing
    db.refresh(created)
    return created
