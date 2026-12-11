"""Add durable telemetry tables and W3C traceparent propagation columns on jobs/attempts.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("traceparent", sa.String(length=128), nullable=True))
    op.add_column("attempts", sa.Column("traceparent", sa.String(length=128), nullable=True))

    op.create_table(
        "telemetry_gpu_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("server_id", sa.Integer(), nullable=False),
        sa.Column("device_uuid", sa.String(length=128), nullable=False),
        sa.Column("device_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("device_name", sa.String(length=255), nullable=False, server_default="GPU"),
        sa.Column("gpu_util_pct", sa.Float(), nullable=True),
        sa.Column("memory_used_mb", sa.Integer(), nullable=True),
        sa.Column("memory_total_mb", sa.Integer(), nullable=True),
        sa.Column("temperature_c", sa.Float(), nullable=True),
        sa.Column("power_watts", sa.Float(), nullable=True),
        sa.Column("xid_errors", sa.JSON(), nullable=False),
        sa.Column("ecc_uncorrected", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("throttled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("unsupported_metrics", sa.JSON(), nullable=False),
        sa.Column("sampled_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_telemetry_gpu_proj_ts", "telemetry_gpu_samples", ["project_id", "sampled_at"])
    op.create_index("ix_telemetry_gpu_srv_uuid", "telemetry_gpu_samples", ["server_id", "device_uuid"])

    op.create_table(
        "telemetry_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("server_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.String(length=128), nullable=False),
        sa.Column("level", sa.String(length=32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("operation_id", sa.String(length=64), nullable=True),
        sa.Column("job_id", sa.String(length=64), nullable=True),
        sa.Column("attempt_id", sa.Integer(), nullable=True),
        sa.Column("timestamp", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_telemetry_logs_proj_ts", "telemetry_logs", ["project_id", "timestamp"])
    op.create_index("ix_telemetry_logs_trace", "telemetry_logs", ["trace_id"])

    op.create_table(
        "telemetry_spans",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trace_id", sa.String(length=64), nullable=False),
        sa.Column("span_id", sa.String(length=64), nullable=False),
        sa.Column("parent_span_id", sa.String(length=64), nullable=True),
        sa.Column("service", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="OK"),
        sa.Column("attributes", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("duration_ms", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("ix_telemetry_spans_trace_start", "telemetry_spans", ["trace_id", "started_at"])
    op.create_index("ix_telemetry_spans_proj_start", "telemetry_spans", ["project_id", "started_at"])

    op.create_table(
        "telemetry_alerts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), nullable=True),
        sa.Column("server_id", sa.Integer(), nullable=False),
        sa.Column("device_uuid", sa.String(length=128), nullable=False),
        sa.Column("severity", sa.String(length=32), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("attempt_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_telemetry_alerts_proj_ts", "telemetry_alerts", ["project_id", "created_at"])


def downgrade() -> None:
    op.drop_table("telemetry_alerts")
    op.drop_table("telemetry_spans")
    op.drop_table("telemetry_logs")
    op.drop_table("telemetry_gpu_samples")
    op.drop_column("attempts", "traceparent")
    op.drop_column("jobs", "traceparent")
