"""SQLAlchemy ORM models for durable, multi-replica telemetry persistence (0026)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Index, Integer, String, Text

from xgpu.db import Base


class TelemetryGpuSampleRow(Base):
    __tablename__ = "telemetry_gpu_samples"

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=True)
    server_id = Column(Integer, nullable=False)
    device_uuid = Column(String(128), nullable=False)
    device_index = Column(Integer, nullable=False, default=0)
    device_name = Column(String(255), nullable=False, default="GPU")
    gpu_util_pct = Column(Float, nullable=True)
    memory_used_mb = Column(Integer, nullable=True)
    memory_total_mb = Column(Integer, nullable=True)
    temperature_c = Column(Float, nullable=True)
    power_watts = Column(Float, nullable=True)
    xid_errors = Column(JSON, nullable=False, default=list)
    ecc_uncorrected = Column(Integer, nullable=False, default=0)
    throttled = Column(Boolean, nullable=False, default=False)
    unsupported_metrics = Column(JSON, nullable=False, default=list)
    sampled_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_telemetry_gpu_proj_ts", "project_id", "sampled_at"),
        Index("ix_telemetry_gpu_srv_uuid", "server_id", "device_uuid"),
    )


class TelemetryLogRow(Base):
    __tablename__ = "telemetry_logs"

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=True)
    server_id = Column(Integer, nullable=True)
    source = Column(String(128), nullable=False)
    level = Column(String(32), nullable=False)
    message = Column(Text, nullable=False)
    trace_id = Column(String(64), nullable=True)
    operation_id = Column(String(64), nullable=True)
    job_id = Column(String(64), nullable=True)
    attempt_id = Column(Integer, nullable=True)
    timestamp = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_telemetry_logs_proj_ts", "project_id", "timestamp"),
        Index("ix_telemetry_logs_trace", "trace_id"),
    )


class TelemetrySpanRow(Base):
    __tablename__ = "telemetry_spans"

    id = Column(Integer, primary_key=True)
    trace_id = Column(String(64), nullable=False)
    span_id = Column(String(64), nullable=False)
    parent_span_id = Column(String(64), nullable=True)
    service = Column(String(64), nullable=False)
    name = Column(String(128), nullable=False)
    project_id = Column(Integer, nullable=True)
    status = Column(String(32), nullable=False, default="OK")
    attributes = Column(JSON, nullable=False, default=dict)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    duration_ms = Column(Float, nullable=False, default=0.0)

    __table_args__ = (
        Index("ix_telemetry_spans_trace_start", "trace_id", "started_at"),
        Index("ix_telemetry_spans_proj_start", "project_id", "started_at"),
    )


class TelemetryAlertRow(Base):
    __tablename__ = "telemetry_alerts"

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, nullable=True)
    server_id = Column(Integer, nullable=False)
    device_uuid = Column(String(128), nullable=False)
    severity = Column(String(32), nullable=False)
    category = Column(String(64), nullable=False)
    code = Column(String(64), nullable=False)
    message = Column(Text, nullable=False)
    attempt_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (Index("ix_telemetry_alerts_proj_ts", "project_id", "created_at"),)
