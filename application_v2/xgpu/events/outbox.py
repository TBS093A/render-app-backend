"""Transactional outbox.

State changes call :func:`emit` inside their own transaction, so an event exists if and only if
the change was committed. :func:`relay_outbox` later publishes pending rows to the event bus.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import JSON, BigInteger, Column, DateTime, String
from sqlalchemy.orm import Session

from xgpu.db import Base, unit_of_work

logger = logging.getLogger(__name__)


class OutboxEvent(Base):
    __tablename__ = "outbox"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    topic = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    published_at = Column(DateTime, nullable=True, index=True)


def job_topic(job_id: str) -> str:
    return f"job.{job_id}"


def server_topic(server_id: int) -> str:
    return f"server.{server_id}"


def emit(db: Session, topic: str, event_type: str, **data) -> None:
    db.add(OutboxEvent(topic=topic, payload={"type": event_type, "at": datetime.utcnow().isoformat(), **data}))


def relay_outbox(bus, batch_size: int = 200) -> int:
    """Publish unpublished events in order; safe to run from several replicas (SKIP LOCKED)."""
    published = 0
    with unit_of_work() as db:
        rows = (
            db.query(OutboxEvent)
            .filter(OutboxEvent.published_at.is_(None))
            .order_by(OutboxEvent.id)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
            .all()
        )
        now = datetime.utcnow()
        for row in rows:
            try:
                bus.publish(row.topic, row.payload)
            except Exception:
                logger.exception("Publishing outbox event %s failed, will retry", row.id)
                break
            row.published_at = now
            published += 1
    return published


def archive_published_outbox(
    db: Session,
    *,
    now: datetime | None = None,
    retention_days: int = 7,
    batch_size: int = 5000,
) -> int:
    """Prune published outbox events older than ``retention_days`` in bounded batches (O04)."""
    from datetime import timedelta

    cutoff = (now or datetime.utcnow()) - timedelta(days=max(0, retention_days))
    ids = [
        row[0]
        for row in (
            db.query(OutboxEvent.id)
            .filter(OutboxEvent.published_at.isnot(None), OutboxEvent.published_at < cutoff)
            .order_by(OutboxEvent.id)
            .limit(batch_size)
            .all()
        )
    ]
    if not ids:
        return 0
    deleted = db.query(OutboxEvent).filter(OutboxEvent.id.in_(ids)).delete(synchronize_session=False)
    db.flush()
    return int(deleted)
