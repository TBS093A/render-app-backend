"""Durable PostgreSQL TelemetryStore plus optional Loki/Tempo QueryGateway adapters."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

from xgpu.db import SessionLocal
from xgpu.telemetry.gpu_health import DeviceHealthSample, HardwareAlert
from xgpu.telemetry.models import (
    TelemetryAlertRow,
    TelemetryGpuSampleRow,
    TelemetryLogRow,
    TelemetrySpanRow,
)
from xgpu.telemetry.otlp import decode_otlp_traces
from xgpu.telemetry.ports import InMemoryTelemetryStore, LogRecord, TraceSpan


def _naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.utcnow()
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.isoformat()


class SqlTelemetryStore:
    """Durable, multi-replica PostgreSQL implementation of MetricsReader, LogsReader, TracesReader & AlertRouter."""

    def record_gpu_samples(
        self, *, server_id: int, project_id: int | None, samples: list[DeviceHealthSample]
    ) -> None:
        with SessionLocal() as db:
            for s in samples:
                db.add(
                    TelemetryGpuSampleRow(
                        project_id=project_id,
                        server_id=server_id,
                        device_uuid=s.device_uuid,
                        device_index=s.device_index,
                        device_name=s.device_name,
                        gpu_util_pct=s.gpu_util_pct,
                        memory_used_mb=s.memory_used_mb,
                        memory_total_mb=s.memory_total_mb,
                        temperature_c=s.temperature_c,
                        power_watts=s.power_watts,
                        xid_errors=list(s.xid_errors),
                        ecc_uncorrected=s.ecc_uncorrected,
                        throttled=s.throttled,
                        unsupported_metrics=list(s.unsupported_metrics),
                        sampled_at=_naive_utc(s.sampled_at),
                    )
                )
            db.commit()

    def query_gpu_history(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        device_uuid: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with SessionLocal() as db:
            q = db.query(TelemetryGpuSampleRow)
            if project_id is not None:
                q = q.filter(TelemetryGpuSampleRow.project_id == project_id)
            if server_id is not None:
                q = q.filter(TelemetryGpuSampleRow.server_id == server_id)
            if device_uuid is not None:
                q = q.filter(TelemetryGpuSampleRow.device_uuid == device_uuid)
            rows = q.order_by(TelemetryGpuSampleRow.id.desc()).limit(limit).all()
            return [
                {
                    "server_id": r.server_id,
                    "project_id": r.project_id,
                    "device_uuid": r.device_uuid,
                    "device_index": r.device_index,
                    "device_name": r.device_name,
                    "gpu_util_pct": r.gpu_util_pct,
                    "memory_used_mb": r.memory_used_mb,
                    "memory_total_mb": r.memory_total_mb,
                    "temperature_c": r.temperature_c,
                    "power_watts": r.power_watts,
                    "xid_errors": list(r.xid_errors or []),
                    "ecc_uncorrected": r.ecc_uncorrected,
                    "throttled": r.throttled,
                    "unsupported_metrics": list(r.unsupported_metrics or []),
                    "sampled_at": _iso_utc(r.sampled_at),
                }
                for r in rows
            ]

    def append_log(self, record: LogRecord) -> None:
        with SessionLocal() as db:
            db.add(
                TelemetryLogRow(
                    project_id=record.project_id,
                    server_id=record.server_id,
                    source=record.source,
                    level=record.level,
                    message=record.message,
                    trace_id=record.trace_id,
                    operation_id=record.operation_id,
                    job_id=record.job_id,
                    attempt_id=record.attempt_id,
                    timestamp=_naive_utc(record.timestamp),
                )
            )
            db.commit()

    def query_logs(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with SessionLocal() as db:
            q = db.query(TelemetryLogRow)
            if project_id is not None:
                q = q.filter(TelemetryLogRow.project_id == project_id)
            if server_id is not None:
                q = q.filter(TelemetryLogRow.server_id == server_id)
            if trace_id is not None:
                q = q.filter(TelemetryLogRow.trace_id == trace_id)
            if operation_id is not None:
                q = q.filter(TelemetryLogRow.operation_id == operation_id)
            rows = q.order_by(TelemetryLogRow.id.desc()).limit(limit).all()
            return [
                {
                    "project_id": r.project_id,
                    "server_id": r.server_id,
                    "source": r.source,
                    "level": r.level,
                    "message": r.message,
                    "trace_id": r.trace_id,
                    "operation_id": r.operation_id,
                    "job_id": r.job_id,
                    "attempt_id": r.attempt_id,
                    "timestamp": _iso_utc(r.timestamp),
                }
                for r in rows
            ]

    def append_span(self, span: TraceSpan) -> None:
        with SessionLocal() as db:
            db.add(
                TelemetrySpanRow(
                    trace_id=span.trace_id,
                    span_id=span.span_id,
                    parent_span_id=span.parent_span_id,
                    service=span.service,
                    name=span.name,
                    project_id=span.project_id,
                    status=span.status,
                    attributes=dict(span.attributes),
                    started_at=_naive_utc(span.started_at),
                    duration_ms=float(span.duration_ms),
                )
            )
            db.commit()

    def get_trace(self, *, trace_id: str, project_id: int | None) -> list[dict[str, Any]]:
        with SessionLocal() as db:
            q = db.query(TelemetrySpanRow).filter(TelemetrySpanRow.trace_id == trace_id)
            if project_id is not None:
                q = q.filter(TelemetrySpanRow.project_id == project_id)
            rows = q.order_by(TelemetrySpanRow.started_at.asc(), TelemetrySpanRow.id.asc()).all()
            return [
                {
                    "trace_id": r.trace_id,
                    "span_id": r.span_id,
                    "parent_span_id": r.parent_span_id,
                    "service": r.service,
                    "name": r.name,
                    "project_id": r.project_id,
                    "status": r.status,
                    "attributes": dict(r.attributes or {}),
                    "started_at": _iso_utc(r.started_at),
                    "duration_ms": r.duration_ms,
                }
                for r in rows
            ]

    def emit_alert(self, alert: HardwareAlert) -> None:
        with SessionLocal() as db:
            db.add(
                TelemetryAlertRow(
                    project_id=alert.project_id,
                    server_id=alert.server_id,
                    device_uuid=alert.device_uuid or "",
                    severity=alert.severity,
                    category=alert.category,
                    code=alert.code,
                    message=alert.detail,
                    attempt_id=alert.attempt_id,
                    created_at=_naive_utc(alert.occurred_at),
                )
            )
            db.commit()

    def list_alerts(
        self,
        *,
        project_id: int | None = None,
        server_id: int | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with SessionLocal() as db:
            q = db.query(TelemetryAlertRow)
            if project_id is not None:
                q = q.filter(TelemetryAlertRow.project_id == project_id)
            if server_id is not None:
                q = q.filter(TelemetryAlertRow.server_id == server_id)
            if category is not None:
                q = q.filter(TelemetryAlertRow.category == category)
            rows = q.order_by(TelemetryAlertRow.id.desc()).limit(limit).all()
            return [
                {
                    "alert_id": str(r.id),
                    "project_id": r.project_id,
                    "server_id": r.server_id,
                    "device_uuid": r.device_uuid or None,
                    "severity": r.severity,
                    "category": r.category,
                    "code": r.code,
                    "detail": r.message,
                    "attempt_id": r.attempt_id,
                    "occurred_at": _iso_utc(r.created_at),
                }
                for r in rows
            ]


class LokiLogQueryAdapter:
    """Read adapter querying Grafana Loki ``/loki/api/v1/query_range`` with server-enforced project labels."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def query_logs(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        selectors = ['service_name=~".+"']
        if project_id is not None:
            selectors.append(f'xgpu_project_id="{int(project_id)}"')
        if server_id is not None:
            selectors.append(f'xgpu_server_id="{int(server_id)}"')
        if trace_id:
            safe_tid = trace_id.replace('"', "")
            selectors.append(f'trace_id="{safe_tid}"')
        if operation_id:
            safe_oid = operation_id.replace('"', "")
            selectors.append(f'operation_id="{safe_oid}"')
        logql = "{" + ",".join(selectors) + "}"
        qs = urllib.parse.urlencode({"query": logql, "limit": str(limit)})
        url = f"{self.base_url}/loki/api/v1/query_range?{qs}"
        req = urllib.request.Request(url, method="GET")  # noqa: S310
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))
        out: list[dict[str, Any]] = []
        for stream_block in (payload.get("data") or {}).get("result") or []:
            labels = stream_block.get("stream") or {}
            for ts_ns, line in stream_block.get("values") or []:
                ts = datetime.fromtimestamp(int(ts_ns) / 1_000_000_000.0, tz=timezone.utc).isoformat()
                out.append(
                    {
                        "project_id": int(labels["xgpu_project_id"]) if labels.get("xgpu_project_id") else project_id,
                        "server_id": int(labels["xgpu_server_id"]) if labels.get("xgpu_server_id") else server_id,
                        "source": labels.get("service_name") or labels.get("source") or "loki",
                        "level": str(labels.get("level") or "INFO").upper(),
                        "message": line,
                        "trace_id": labels.get("trace_id") or trace_id,
                        "operation_id": labels.get("operation_id") or operation_id,
                        "job_id": labels.get("job_id"),
                        "attempt_id": int(labels["attempt_id"]) if labels.get("attempt_id") else None,
                        "timestamp": ts,
                    }
                )
        return out[:limit]


class TempoTraceQueryAdapter:
    """Read adapter querying Grafana Tempo ``/api/traces/{trace_id}`` (OTLP JSON) with project filtering."""

    def __init__(self, base_url: str, *, timeout_seconds: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    def get_trace(self, *, trace_id: str, project_id: int | None) -> list[dict[str, Any]]:
        safe_id = urllib.parse.quote(trace_id, safe="")
        url = f"{self.base_url}/api/traces/{safe_id}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")  # noqa: S310
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:  # noqa: S310
            payload = json.loads(resp.read().decode("utf-8"))
        # Tempo returns {"batches": [...]} using the exact same ResourceSpans structure as OTLP JSON
        normalized = {"resourceSpans": payload.get("batches") or payload.get("resourceSpans") or []}
        decoded = decode_otlp_traces(normalized, project_id=None)
        results: list[dict[str, Any]] = []
        for span in decoded:
            raw_pid = span.attributes.get("xgpu.project_id")
            span_pid = int(raw_pid) if raw_pid is not None and str(raw_pid).isdigit() else None
            if project_id is not None and span_pid != project_id:
                continue
            item = span.to_dict()
            item["project_id"] = span_pid
            results.append(item)
        results.sort(key=lambda s: s["started_at"])
        return results


class CompositeTelemetryStore:
    """Delegates durable writes/reads to ``primary`` (PostgreSQL) and optionally queries Loki/Tempo."""

    def __init__(
        self,
        primary: Any,
        *,
        loki: LokiLogQueryAdapter | None = None,
        tempo: TempoTraceQueryAdapter | None = None,
    ) -> None:
        self.primary = primary
        self.loki = loki
        self.tempo = tempo

    def record_gpu_samples(self, *, server_id: int, project_id: int | None, samples: list[DeviceHealthSample]) -> None:
        self.primary.record_gpu_samples(server_id=server_id, project_id=project_id, samples=samples)

    def query_gpu_history(
        self, *, project_id: int | None, server_id: int | None = None, device_uuid: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self.primary.query_gpu_history(
            project_id=project_id, server_id=server_id, device_uuid=device_uuid, limit=limit
        )

    def append_log(self, record: LogRecord) -> None:
        self.primary.append_log(record)

    def query_logs(
        self,
        *,
        project_id: int | None,
        server_id: int | None = None,
        trace_id: str | None = None,
        operation_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if self.loki is not None:
            try:
                external = self.loki.query_logs(
                    project_id=project_id,
                    server_id=server_id,
                    trace_id=trace_id,
                    operation_id=operation_id,
                    limit=limit,
                )
                if external:
                    return external
            except Exception:
                pass
        return self.primary.query_logs(
            project_id=project_id,
            server_id=server_id,
            trace_id=trace_id,
            operation_id=operation_id,
            limit=limit,
        )

    def append_span(self, span: TraceSpan) -> None:
        self.primary.append_span(span)

    def get_trace(self, *, trace_id: str, project_id: int | None) -> list[dict[str, Any]]:
        local_spans = self.primary.get_trace(trace_id=trace_id, project_id=project_id)
        if self.tempo is None:
            return local_spans
        try:
            tempo_spans = self.tempo.get_trace(trace_id=trace_id, project_id=project_id)
        except Exception:
            return local_spans
        seen = {s["span_id"] for s in local_spans}
        merged = list(local_spans)
        for sp in tempo_spans:
            if sp["span_id"] not in seen:
                merged.append(sp)
                seen.add(sp["span_id"])
        merged.sort(key=lambda s: s["started_at"])
        return merged

    def emit_alert(self, alert: HardwareAlert) -> None:
        self.primary.emit_alert(alert)

    def list_alerts(
        self, *, project_id: int | None = None, server_id: int | None = None, category: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        return self.primary.list_alerts(project_id=project_id, server_id=server_id, category=category, limit=limit)


def build_telemetry_store(settings) -> Any:
    """Build the configured telemetry store (PostgreSQL durable by default + optional Loki/Tempo)."""
    backend = getattr(settings, "telemetry_backend", "sql")
    primary: Any = InMemoryTelemetryStore() if backend == "memory" else SqlTelemetryStore()
    loki_url = getattr(settings, "loki_url", "") or ""
    tempo_url = getattr(settings, "tempo_url", "") or ""
    if loki_url or tempo_url:
        return CompositeTelemetryStore(
            primary,
            loki=LokiLogQueryAdapter(loki_url) if loki_url else None,
            tempo=TempoTraceQueryAdapter(tempo_url) if tempo_url else None,
        )
    return primary
