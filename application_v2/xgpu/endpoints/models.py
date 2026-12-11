import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from xgpu.db import Base


class RequestStatus(str, enum.Enum):
    PENDING = "PENDING"  # waiting for a replica
    CLAIMED = "CLAIMED"  # handed to a replica's agent (attempt_id), not answered yet
    DONE = "DONE"
    FAILED = "FAILED"


REQUEST_OPEN = frozenset({RequestStatus.PENDING, RequestStatus.CLAIMED})


class InferenceEndpoint(Base):
    """An AI model of the catalog served on demand ("serverless GPU").

    ``params`` are the inference-server workload params of its replicas (model, task, device).
    Each replica is an ordinary job (``jobs.endpoint_id``) whose one long-running task serves
    requests until it is cancelled. The reconciler scales them between ``min_replicas`` and
    ``max_replicas``: up when requests wait (one replica per ``target_backlog`` open requests),
    down to ``min_replicas`` (0: scale to zero) after ``idle_seconds`` without a request.
    """

    __tablename__ = "inference_endpoints"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(200), nullable=False)
    params = Column(JSON, nullable=False)
    min_replicas = Column(Integer, nullable=False, default=0)
    max_replicas = Column(Integer, nullable=False, default=1)
    target_backlog = Column(Integer, nullable=False, default=8)
    idle_seconds = Column(Integer, nullable=False, default=600)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_request_at = Column(DateTime, nullable=True)

    replicas = relationship("Job", back_populates="endpoint")
    revisions = relationship(
        "EndpointRevision",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="EndpointRevision.revision_number",
    )
    requests = relationship(
        "EndpointRequest",
        back_populates="endpoint",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class EndpointRevision(Base):
    """Immutable versioned deployment of an InferenceEndpoint for canary rollouts & rollback."""

    __tablename__ = "endpoint_revisions"
    id = Column(String(36), primary_key=True, default=lambda: f"erev-{uuid.uuid4().hex[:12]}")
    endpoint_id = Column(
        String(36),
        ForeignKey("inference_endpoints.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    revision_number = Column(Integer, nullable=False)
    params = Column(JSON, nullable=False)
    runtime_id = Column(String(64), nullable=False, default="simple-transformers")
    traffic_weight = Column(Integer, nullable=False, default=0)
    state = Column(String(32), nullable=False, default="WARMING_UP")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    activated_at = Column(DateTime, nullable=True)

    endpoint = relationship("InferenceEndpoint", back_populates="revisions")


class EndpointRequest(Base):
    __tablename__ = "endpoint_requests"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    endpoint_id = Column(
        String(36),
        ForeignKey("inference_endpoints.id", ondelete="CASCADE"),
        nullable=False,
    )
    revision_id = Column(
        String(36),
        ForeignKey("endpoint_revisions.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    status = Column(
        Enum(RequestStatus, name="request_status"),
        nullable=False,
        default=RequestStatus.PENDING,
    )
    input = Column(JSON, nullable=False)
    output = Column(JSON, nullable=True)
    stream_chunks = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    attempt_id = Column(
        Integer,
        ForeignKey("attempts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    claimed_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_endpoint_requests_queue", "endpoint_id", "status", "created_at"),
    )

    endpoint = relationship("InferenceEndpoint", back_populates="requests")

