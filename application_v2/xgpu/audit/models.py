"""Append-only AuditEvent ORM model (G05).

Dedicated write path distinct from transactional outbox: retains full actor/action/resource
provenance and sanitized before/after diffs without secret values.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Column, DateTime, ForeignKey, Index, Integer, String

from xgpu.db import Base


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id = Column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    actor_type = Column(String(32), nullable=False)  # user | pat | service_account | agent | system
    actor_id = Column(String(128), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    action = Column(String(128), nullable=False, index=True)
    resource_type = Column(String(64), nullable=False, index=True)
    resource_id = Column(String(128), nullable=False, index=True)
    request_id = Column(String(64), nullable=True, index=True)
    before = Column(JSON, nullable=True)
    after = Column(JSON, nullable=True)
    meta = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_audit_events_project_time", "project_id", "occurred_at"),
    )
