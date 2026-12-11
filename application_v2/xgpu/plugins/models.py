"""Persistence models for the XGPU Plugin Registry and unified async Operations (PLG02, PLG04)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from xgpu.db import Base


class PluginState(str, enum.Enum):
    INSTALLED = "INSTALLED"
    ENABLED = "ENABLED"
    DISABLED = "DISABLED"
    DEGRADED = "DEGRADED"


class PluginHealthStatus(str, enum.Enum):
    UNKNOWN = "UNKNOWN"
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    UNREACHABLE = "UNREACHABLE"


class OperationStatus(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


OPERATION_TERMINAL = frozenset(
    {
        OperationStatus.SUCCEEDED,
        OperationStatus.FAILED,
        OperationStatus.CANCELLED,
        OperationStatus.TIMED_OUT,
    }
)


class PluginInstallation(Base):
    """Registered plugin manifest, lifecycle state, and health status (PLG02)."""

    __tablename__ = "plugin_installations"

    id = Column(Integer, primary_key=True, index=True)
    plugin_id = Column(String(64), unique=True, nullable=False, index=True)
    name = Column(String(128), nullable=False)
    version = Column(String(64), nullable=False)
    kind = Column(String(32), nullable=False, default="integration")
    tool_namespace = Column(String(32), unique=True, nullable=False, index=True)
    base_url = Column(String(512), nullable=True)
    # GitHub repository and tag/branch the manifest came from (install from GitHub); null when the
    # manifest was registered by hand. The manifest version is the contract version and does not
    # change per release, so upgrades are detected on source_ref.
    source_repo = Column(String(200), nullable=True)
    source_ref = Column(String(200), nullable=True)
    manifest = Column(JSON, nullable=False)
    state = Column(
        Enum(PluginState, name="plugin_state"),
        nullable=False,
        default=PluginState.INSTALLED,
        server_default=PluginState.INSTALLED.name,
        index=True,
    )
    health_status = Column(
        Enum(PluginHealthStatus, name="plugin_health_status"),
        nullable=False,
        default=PluginHealthStatus.UNKNOWN,
        server_default=PluginHealthStatus.UNKNOWN.name,
    )
    last_health_check_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    catalog_revision = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class PluginOperation(Base):
    """Unified durable operation record shared across REST, UI, and MCP (PLG04, ADR A03)."""

    __tablename__ = "plugin_operations"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    plugin_id = Column(
        String(64),
        ForeignKey("plugin_installations.plugin_id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    operation_name = Column(String(128), nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=True)
    actor_type = Column(String(32), nullable=False)
    actor_id = Column(String(64), nullable=False)
    caller_plugin_id = Column(String(64), nullable=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    correlation_id = Column(String(64), nullable=True, index=True)

    status = Column(
        Enum(OperationStatus, name="plugin_operation_status"),
        nullable=False,
        default=OperationStatus.PENDING,
        server_default=OperationStatus.PENDING.name,
        index=True,
    )
    mode = Column(String(16), nullable=False, default="async")
    cancel_semantics = Column(String(64), nullable=False, default="best_effort_no_auto_rollback")
    steps = Column(JSON, nullable=False, default=list)
    progress = Column(Float, nullable=False, default=0.0)
    deadline_at = Column(DateTime, nullable=True)
    input_payload = Column(JSON, nullable=False, default=dict)
    output_payload = Column(JSON, nullable=True)
    error = Column(Text, nullable=True)
    logs_url = Column(String(512), nullable=True)
    artifacts = Column(JSON, nullable=False, default=list)

    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "plugin_id",
            "operation_name",
            "idempotency_key",
            name="uq_plugin_operations_idempotency",
        ),
        Index("ix_plugin_operations_plugin_status", "plugin_id", "status"),
    )
