import uuid
from datetime import datetime

from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from xgpu.db import Base
from xgpu.jobs.domain import AttemptStatus, JobStatus, TaskStatus, Verification


def _uuid() -> str:
    return str(uuid.uuid4())


class Job(Base):
    """A user's request to run one workload (e.g. render frames 1-250 of a model)."""

    __tablename__ = "jobs"
    id = Column(String(36), primary_key=True, default=_uuid)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    workload_type = Column(String, nullable=False, index=True)
    params = Column(JSON, nullable=False, default=dict)
    status = Column(Enum(JobStatus, name="job_status"), nullable=False, default=JobStatus.PENDING, index=True)
    priority = Column(Integer, nullable=False, default=0)
    cancel_requested = Column(Boolean, nullable=False, default=False)
    error = Column(Text, nullable=True)
    result = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    # Client-chosen key (Idempotency-Key header): resubmitting with the same key returns this job.
    idempotency_key = Column(String(128), nullable=True)
    # Set for the jobs of a pipeline: which pipeline and which step (0-based).
    pipeline_id = Column(String(36), ForeignKey("pipelines.id", ondelete="SET NULL"), nullable=True, index=True)
    pipeline_step = Column(Integer, nullable=True)
    # Set for the jobs of a sweep: which sweep and which trial (0-based).
    sweep_id = Column(String(36), ForeignKey("sweeps.id", ondelete="SET NULL"), nullable=True, index=True)
    sweep_trial = Column(Integer, nullable=True)
    # Set for the replicas of an inference endpoint (and optional canary revision).
    endpoint_id = Column(String(36), ForeignKey("inference_endpoints.id", ondelete="SET NULL"), nullable=True, index=True)
    revision_id = Column(String(36), ForeignKey("endpoint_revisions.id", ondelete="SET NULL"), nullable=True, index=True)
    # Declarative compute pool / selector / toleration constraints (S03)
    placement = Column(JSON, nullable=True)
    # Authorized project-scoped secret names (never values, G04)
    secret_refs = Column(JSON, nullable=True)
    # W3C Trace Context traceparent captured on submission for end-to-end tracing
    traceparent = Column(String(128), nullable=True)
    # Estimated project budget reserved atomically on submission (released on terminal state)
    budget_reserved_amount = Column(Numeric(14, 4), nullable=False, default=Decimal("0.0000"), server_default="0")
    # Pinned dataset bindings [{"dataset_id": int, "version": int | None}] for active-job delete protection
    dataset_refs = Column(JSON, nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_jobs_user_idempotency_key"),)

    pipeline = relationship("Pipeline", back_populates="jobs")
    sweep = relationship("Sweep", back_populates="jobs")
    endpoint = relationship("InferenceEndpoint", back_populates="replicas")
    groups = relationship("TaskGroup", back_populates="job", cascade="all, delete-orphan", order_by="TaskGroup.index")
    tasks = relationship("Task", back_populates="job", cascade="all, delete-orphan", order_by="Task.index")


class TaskGroup(Base):
    """Tasks that must start together (gang). Size 1 for independent tasks such as render chunks."""

    __tablename__ = "task_groups"
    id = Column(Integer, primary_key=True)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    index = Column(Integer, nullable=False)
    size = Column(Integer, nullable=False, default=1)
    status = Column(
        Enum(TaskStatus, name="task_group_status"), nullable=False, default=TaskStatus.PENDING, index=True
    )
    site = Column(String, nullable=True)  # site the gang was placed on
    # Structured pending diagnosis persisted by the reconciler (S04)
    pending_reason = Column(String(64), nullable=True)
    pending_detail = Column(String(500), nullable=True)
    pending_histogram = Column(JSON, nullable=True)
    last_schedule_attempt_at = Column(DateTime, nullable=True)
    # Typed retry backoff & OOM VRAM escalation override (T05)
    retry_after_at = Column(DateTime, nullable=True)
    min_gpu_memory_mb_override = Column(Integer, nullable=True)

    job = relationship("Job", back_populates="groups")
    tasks = relationship("Task", back_populates="group", order_by="Task.rank")


class Task(Base):
    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    group_id = Column(Integer, ForeignKey("task_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    index = Column(Integer, nullable=False)  # position within the job
    rank = Column(Integer, nullable=False, default=0)  # position within the group (0 = master for gangs)
    spec = Column(JSON, nullable=False, default=dict)
    status = Column(Enum(TaskStatus, name="task_status"), nullable=False, default=TaskStatus.PENDING, index=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    progress = Column(Float, nullable=False, default=0.0)
    error = Column(Text, nullable=True)
    # Result verification (xgpu.verification): a check task re-does a sample of another task's
    # work on a different node; the checked task records the verdict.
    verifies_task_id = Column(Integer, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=True, index=True)
    verification = Column(Enum(Verification, name="task_verification"), nullable=True)

    job = relationship("Job", back_populates="tasks")
    verifies = relationship("Task", remote_side=[id], foreign_keys=[verifies_task_id])

    @property
    def is_check(self) -> bool:
        return self.verifies_task_id is not None
    group = relationship("TaskGroup", back_populates="tasks")
    attempt_list = relationship("Attempt", back_populates="task", cascade="all, delete-orphan", order_by="Attempt.id")


class Attempt(Base):
    """One execution of a task on one server, held by a lease the agent renews with heartbeats."""

    __tablename__ = "attempts"
    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True)
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="SET NULL"), nullable=True, index=True)
    status = Column(Enum(AttemptStatus, name="attempt_status"), nullable=False, default=AttemptStatus.ASSIGNED)
    lease_expires_at = Column(DateTime, nullable=False)
    assigned_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    progress = Column(Float, nullable=False, default=0.0)
    error = Column(Text, nullable=True)
    log_tail = Column(Text, nullable=True)
    # how far its time on the node has been billed (xgpu.billing.service.meter_usage)
    metered_until = Column(DateTime, nullable=True)
    # exact resources reserved by the scheduler for this attempt (R01 + R02)
    allocated_cpu_cores = Column(Float, nullable=False, default=0.0, server_default="0")
    allocated_ram_mb = Column(Integer, nullable=False, default=0, server_default="0")
    allocated_gpu_uuids = Column(JSON, nullable=True)
    # graceful preemption / drain checkpoint window (T04)
    checkpoint_requested_at = Column(DateTime, nullable=True)
    checkpoint_deadline_at = Column(DateTime, nullable=True)
    checkpoint_reason = Column(Text, nullable=True)
    # W3C Trace Context child traceparent created by scheduler for agent execution
    traceparent = Column(String(128), nullable=True)
    # Explicit readiness timestamp once a serving replica finishes loading its model weights
    ready_at = Column(DateTime, nullable=True)

    task = relationship("Task", back_populates="attempt_list")
    server = relationship("Server")
    device_leases = relationship("DeviceLease", back_populates="attempt", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_attempts_status_lease", "status", "lease_expires_at"),
        Index("ix_attempts_checkpoint_deadline", "status", "checkpoint_deadline_at"),
    )


class DeviceLease(Base):
    """Atomic, fenced reservation of one specific GPU device (by UUID) for an Attempt (R02)."""

    __tablename__ = "device_leases"
    id = Column(Integer, primary_key=True)
    attempt_id = Column(Integer, ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="CASCADE"), nullable=False)
    device_uuid = Column(String(128), nullable=False)
    device_index = Column(Integer, nullable=True)
    device_name = Column(String(255), nullable=True)
    memory_mb = Column(Integer, nullable=True)
    active = Column(Boolean, nullable=False, default=True)
    leased_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    released_at = Column(DateTime, nullable=True)

    attempt = relationship("Attempt", back_populates="device_leases")
    server = relationship("Server")

    __table_args__ = (
        Index("ix_device_leases_server_active", "server_id", "active"),
    )
