"""Telemetry storage & query Ports (MetricsReader, LogsReader, TracesReader, AlertRouter) (OBS02, O01, O02).

Core PostgreSQL stays strictly for state, inventory, and audit — raw telemetry samples live in
dedicated telemetry backends (Prometheus/Loki/Tempo in production, bounded in-memory ring buffers
for local-lab & deterministic tests) accessed exclusively through these ports.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from xgpu.telemetry.gpu_health import DeviceHealthSample, HardwareAlert


@dataclass(frozen=True)
class LogRecord:
    project_id: int | None
    server_id: int | None
    source: str
    level: str
    message: str  # multiline tracebacks preserved intact
    trace_id: str | None = None
    operation_id: str | None = None
    job_id: str | None = None
    attempt_id: int | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "server_id": self.server_id,
            "source": self.source,
            "level": self.level,
            "message": self.message,
            "trace_id": self.trace_id,
            "operation_id": self.operation_id,
            "job_id": self.job_id,
            "attempt_id": self.attempt_id,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(frozen=True)
class TraceSpan:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    service: str
    name: str
    project_id: int | None
    status: str = "OK"
    attributes: dict[str, Any] = field(default_factory=dict)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    duration_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "service": self.service,
            "name": self.name,
            "project_id": self.project_id,
            "status": self.status,
            "attributes": dict(self.attributes),
            "started_at": self.started_at.isoformat(),
            "duration_ms": self.duration_ms,
        }


class MetricsReader(Protocol):
    def record_gpu_samples(self, *, server_id: int, project_id: int | None, samples: list[DeviceHealthSample]) -> None: ...
    def query_gpu_history(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        device_uuid: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class LogsReader(Protocol):
    def append_log(self, record: LogRecord) -> None: ...
    def query_logs(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class TracesReader(Protocol):
    def append_span(self, span: TraceSpan) -> None: ...
    def get_trace(self, *, trace_id: str, project_id: int | None) -> list[dict[str, Any]]: ...


class AlertRouter(Protocol):
    def emit_alert(self, alert: HardwareAlert) -> None: ...
    def list_alerts(
        self,
        *,
        project_id: int | None = None,
        server_id: int | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class InMemoryTelemetryStore:
    """Bounded local-lab / test implementation of MetricsReader, LogsReader, TracesReader & AlertRouter."""

    def __init__(self, *, max_entries: int = 5000) -> None:
        self._gpu_history: deque[dict[str, Any]] = deque(maxlen=max_entries)
        self._logs: deque[LogRecord] = deque(maxlen=max_entries)
        self._spans: deque[TraceSpan] = deque(maxlen=max_entries)
        self._alerts: deque[HardwareAlert] = deque(maxlen=max_entries)

    def record_gpu_samples(self, *, server_id: int, project_id: int | None, samples: list[DeviceHealthSample]) -> None:
        for s in samples:
            self._gpu_history.append({"server_id": server_id, "project_id": project_id, **s.to_dict()})

    def query_gpu_history(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        device_uuid: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        out = []
        for entry in reversed(self._gpu_history):
            if project_id is not None and entry["project_id"] != project_id:
                continue
            if server_id is not None and entry["server_id"] != server_id:
                continue
            if device_uuid is not None and entry["device_uuid"] != device_uuid:
                continue
            out.append(entry)
            if len(out) >= limit:
                break
        return out

    def append_log(self, record: LogRecord) -> None:
        self._logs.append(record)

    def query_logs(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        out = []
        for rec in reversed(self._logs):
            if project_id is not None and rec.project_id != project_id:
                continue
            if server_id is not None and rec.server_id != server_id:
                continue
            if trace_id is not None and rec.trace_id != trace_id:
                continue
            if operation_id is not None and rec.operation_id != operation_id:
                continue
            out.append(rec.to_dict())
            if len(out) >= limit:
                break
        return out

    def append_span(self, span: TraceSpan) -> None:
        self._spans.append(span)

    def get_trace(self, *, trace_id: str, project_id: int | None) -> list[dict[str, Any]]:
        spans = [
            s.to_dict()
            for s in self._spans
            if s.trace_id == trace_id and (project_id is None or s.project_id == project_id)
        ]
        spans.sort(key=lambda item: item["started_at"])
        return spans

    def emit_alert(self, alert: HardwareAlert) -> None:
        self._alerts.append(alert)

    def list_alerts(
        self,
        *,
        project_id: int | None = None,
        server_id: int | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        out = []
        for a in reversed(self._alerts):
            if project_id is not None and a.project_id != project_id:
                continue
            if server_id is not None and a.server_id != server_id:
                continue
            if category is not None and a.category != category:
                continue
            out.append(a.to_dict())
            if len(out) >= limit:
                break
        return out
