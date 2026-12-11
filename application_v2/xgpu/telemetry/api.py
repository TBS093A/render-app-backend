"""Authorized Telemetry QueryGateway and GPU Hardware Health Ingestion API (O01, O02, OBS02).

Security invariants:
- Frontend and operators query telemetry strictly through this authorized QueryGateway.
- Any client-supplied tenant spoofing headers (``X-Tenant-Id``, ``X-Scope-OrgID``) are ignored:
  project boundaries are derived strictly from the authenticated ``Principal`` and verified via
  ``require_project_access``.
- Project A can NEVER read Project B's metrics, logs, traces, or alerts.
- Critical GPU health failures (XID/ECC/thermal) automatically quarantine the affected node
  (``NodeLifecycleState.QUARANTINED``, S05) and emit device-UUID alerts correlated with active
  ``DeviceLease.attempt_id``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.authz.guards import load_readable
from xgpu.authz.policy import SERVERS
from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.live import active_workloads
from xgpu.compute.models import Server
from xgpu.db import get_db
from xgpu.events.outbox import emit, server_topic
from xgpu.jobs.models import DeviceLease
from xgpu.secrets.masking import mask_text
from xgpu.telemetry.gpu_health import DeviceHealthSample, evaluate_gpu_health
from xgpu.telemetry.ports import LogRecord, TraceSpan
from xgpu.tenancy.service import require_project_access

router = APIRouter(prefix="/telemetry/v1", tags=["telemetry"])


def get_telemetry_store(request: Request) -> Any:
    store = getattr(request.app.state, "telemetry_store", None)
    if store is None:
        from xgpu.config import get_settings
        from xgpu.telemetry.sql_store import build_telemetry_store

        store = build_telemetry_store(get_settings())
        request.app.state.telemetry_store = store
    return store


def _resolve_authorized_project(db: Session, principal: Principal, requested_project_id: int | None) -> int | None:
    """Resolve the single authorized project boundary, rejecting cross-project access (OBS02)."""
    if principal.project_id is not None:
        if requested_project_id is not None and requested_project_id != principal.project_id:
            raise HTTPException(status_code=403, detail="Cross-project telemetry access denied")
        require_project_access(db, principal, principal.project_id, write=False)
        return principal.project_id
    if requested_project_id is not None:
        require_project_access(db, principal, requested_project_id, write=False)
        return requested_project_id
    if not principal.is_admin:
        raise HTTPException(status_code=400, detail="project_id is required for non-admin telemetry queries")
    return None


class GpuSampleIn(BaseModel):
    device_uuid: str = Field(min_length=1, max_length=128)
    device_index: int = Field(default=0, ge=0)
    device_name: str = Field(default="GPU", max_length=255)
    gpu_util_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    memory_used_mb: int | None = Field(default=None, ge=0)
    memory_total_mb: int | None = Field(default=None, ge=0)
    temperature_c: float | None = None
    power_watts: float | None = Field(default=None, ge=0.0)
    xid_errors: list[int] = Field(default_factory=list)
    ecc_uncorrected: int = Field(default=0, ge=0)
    throttled: bool = False
    unsupported_metrics: list[str] = Field(default_factory=list)


class GpuHealthIngestSchema(BaseModel):
    server_id: int
    samples: list[GpuSampleIn] = Field(min_length=1, max_length=64)


class LogIngestSchema(BaseModel):
    project_id: int | None = None
    server_id: int | None = None
    source: str = Field(default="xgpu-agent", max_length=128)
    level: str = Field(default="INFO", max_length=32)
    message: str = Field(min_length=1, max_length=65536)
    trace_id: str | None = Field(default=None, max_length=64)
    operation_id: str | None = Field(default=None, max_length=64)
    job_id: str | None = Field(default=None, max_length=64)
    attempt_id: int | None = None
    redact_values: list[str] = Field(default_factory=list)


class TraceSpanIngestSchema(BaseModel):
    trace_id: str = Field(min_length=1, max_length=64)
    span_id: str = Field(min_length=1, max_length=64)
    parent_span_id: str | None = Field(default=None, max_length=64)
    service: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    project_id: int | None = None
    status: str = Field(default="OK", max_length=32)
    attributes: dict[str, Any] = Field(default_factory=dict)
    duration_ms: float = Field(default=0.0, ge=0.0)


@router.post("/ingest/gpu-health")
def ingest_gpu_health(
    data: GpuHealthIngestSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Ingest per-device GPU telemetry, correlate with active DeviceLeases, and auto-quarantine on critical faults (O01)."""
    server = db.get(Server, data.server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="Server not found")
    if server.project_id is not None:
        require_project_access(db, principal, server.project_id, write=True)
    elif not principal.is_admin and server.user_id != principal.user_id:
        raise HTTPException(status_code=403, detail="Not enough permissions for this server")

    now = datetime.utcnow()
    samples = [
        DeviceHealthSample(
            device_uuid=s.device_uuid,
            device_index=s.device_index,
            device_name=s.device_name,
            gpu_util_pct=s.gpu_util_pct,
            memory_used_mb=s.memory_used_mb,
            memory_total_mb=s.memory_total_mb,
            temperature_c=s.temperature_c,
            power_watts=s.power_watts,
            xid_errors=tuple(s.xid_errors),
            ecc_uncorrected=s.ecc_uncorrected,
            throttled=s.throttled,
            unsupported_metrics=tuple(s.unsupported_metrics),
        )
        for s in data.samples
    ]
    store.record_gpu_samples(server_id=server.id, project_id=server.project_id, samples=samples)

    active_leases = (
        db.query(DeviceLease.device_uuid, DeviceLease.attempt_id)
        .filter(DeviceLease.server_id == server.id, DeviceLease.active.is_(True))
        .all()
    )
    leases_by_uuid = {uuid: attempt_id for uuid, attempt_id in active_leases}
    alerts = evaluate_gpu_health(
        server_id=server.id,
        project_id=server.project_id,
        samples=samples,
        active_leases_by_uuid=leases_by_uuid,
    )

    from xgpu.observability import gpu_hardware_alerts

    quarantined = False
    critical_alerts = [a for a in alerts if a.severity == "CRITICAL"]
    for alert in alerts:
        store.emit_alert(alert)
        gpu_hardware_alerts.labels(severity=alert.severity, code=alert.code).inc()
        emit(
            db,
            server_topic(server.id),
            "server.hardware_alert",
            **alert.to_dict(),
        )
    if critical_alerts and server.lifecycle_state != NodeLifecycleState.QUARANTINED:
        previous = server.lifecycle_state or NodeLifecycleState.SCHEDULABLE
        reason = "; ".join(f"{a.code} ({a.device_uuid})" for a in critical_alerts[:3])
        server.lifecycle_state = NodeLifecycleState.QUARANTINED
        server.lifecycle_reason = f"Auto-quarantined on hardware fault: {reason}"
        server.lifecycle_updated_at = now
        quarantined = True
        emit(
            db,
            server_topic(server.id),
            "server.lifecycle_changed",
            server_id=server.id,
            previous_state=previous.value,
            lifecycle_state=NodeLifecycleState.QUARANTINED.value,
            reason=server.lifecycle_reason,
        )
        record_audit(
            db,
            actor=(principal.kind.value, str(principal.actor_id)),
            action="server.lifecycle.auto_quarantine",
            resource_type="server",
            resource_id=server.id,
            project_id=server.project_id,
            before={"lifecycle_state": previous.value},
            after={"lifecycle_state": NodeLifecycleState.QUARANTINED.value, "reason": server.lifecycle_reason},
            now=now,
        )
    db.commit()
    return {
        "server_id": server.id,
        "samples_recorded": len(samples),
        "quarantined": quarantined,
        "lifecycle_state": (server.lifecycle_state or NodeLifecycleState.SCHEDULABLE).value,
        "alerts": [a.to_dict() for a in alerts],
    }


@router.post("/ingest/logs", status_code=201)
def ingest_log(
    data: LogIngestSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    project_id = _resolve_authorized_project(db, principal, data.project_id)
    cleaned = mask_text(data.message, tuple(data.redact_values)) if data.redact_values else data.message
    rec = LogRecord(
        project_id=project_id,
        server_id=data.server_id,
        source=data.source,
        level=data.level.upper(),
        message=cleaned or "",
        trace_id=data.trace_id,
        operation_id=data.operation_id,
        job_id=data.job_id,
        attempt_id=data.attempt_id,
    )
    store.append_log(rec)
    return rec.to_dict()


@router.post("/ingest/traces", status_code=201)
def ingest_trace_span(
    data: TraceSpanIngestSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    project_id = _resolve_authorized_project(db, principal, data.project_id)
    span = TraceSpan(
        trace_id=data.trace_id,
        span_id=data.span_id,
        parent_span_id=data.parent_span_id,
        service=data.service,
        name=data.name,
        project_id=project_id,
        status=data.status,
        attributes=dict(data.attributes),
        duration_ms=data.duration_ms,
    )
    store.append_span(span)
    return span.to_dict()


@router.post("/otlp/v1/logs")
def ingest_otlp_logs(
    payload: dict[str, Any],
    project_id: int | None = None,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Standard OpenTelemetry OTLP/HTTP JSON log ingestion endpoint (``otlphttp`` exporter)."""
    from xgpu.telemetry.otlp import decode_otlp_logs

    auth_project = _resolve_authorized_project(db, principal, project_id)
    records = decode_otlp_logs(payload, project_id=auth_project)
    for rec in records:
        store.append_log(rec)
    return {"partialSuccess": {}, "accepted": len(records)}


@router.post("/otlp/v1/traces")
def ingest_otlp_traces(
    payload: dict[str, Any],
    project_id: int | None = None,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Standard OpenTelemetry OTLP/HTTP JSON trace ingestion endpoint (``otlphttp`` exporter)."""
    from xgpu.telemetry.otlp import decode_otlp_traces

    auth_project = _resolve_authorized_project(db, principal, project_id)
    spans = decode_otlp_traces(payload, project_id=auth_project)
    for span in spans:
        store.append_span(span)
    return {"partialSuccess": {}, "accepted": len(spans)}


@router.post("/otlp/v1/metrics")
def ingest_otlp_metrics(
    payload: dict[str, Any],
    project_id: int | None = None,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Standard OpenTelemetry OTLP/HTTP JSON GPU/DCGM metrics ingestion endpoint (``otlphttp`` exporter)."""
    from xgpu.telemetry.otlp import decode_otlp_metrics

    auth_project = _resolve_authorized_project(db, principal, project_id)
    grouped = decode_otlp_metrics(payload, project_id=auth_project)
    accepted = 0
    for server_id, samples in grouped.items():
        target_project = auth_project
        if server_id > 0:
            server = db.get(Server, server_id)
            if server is None:
                raise HTTPException(status_code=404, detail=f"Server {server_id} not found")
            if server.project_id is not None:
                require_project_access(db, principal, server.project_id, write=True)
                if auth_project is not None and server.project_id != auth_project:
                    raise HTTPException(status_code=403, detail="Cross-project server metrics denied")
                target_project = server.project_id
            elif not principal.is_admin and server.user_id != principal.user_id:
                raise HTTPException(status_code=403, detail="Not enough permissions for this server")
        store.record_gpu_samples(server_id=server_id, project_id=target_project, samples=samples)
        accepted += len(samples)
    return {"partialSuccess": {}, "accepted": accepted}


@router.get("/metrics")
def query_metrics(
    project_id: int | None = None,
    server_id: int | None = None,
    device_uuid: str | None = None,
    limit: int = 100,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Tenant-isolated Metrics QueryGateway (ignores spoofed X-Tenant-Id / X-Scope-OrgID headers, OBS02)."""
    auth_project = _resolve_authorized_project(db, principal, project_id)
    items = store.query_gpu_history(
        project_id=auth_project,
        server_id=server_id,
        device_uuid=device_uuid,
        limit=max(1, min(limit, 500)),
    )
    return {"project_id": auth_project, "items": items}


@router.get("/logs")
def query_logs(
    project_id: int | None = None,
    server_id: int | None = None,
    trace_id: str | None = None,
    operation_id: str | None = None,
    limit: int = 100,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Tenant-isolated Logs QueryGateway preserving multiline tracebacks (OBS02)."""
    auth_project = _resolve_authorized_project(db, principal, project_id)
    items = store.query_logs(
        project_id=auth_project,
        server_id=server_id,
        trace_id=trace_id,
        operation_id=operation_id,
        limit=max(1, min(limit, 500)),
    )
    return {"project_id": auth_project, "items": items}


@router.get("/traces/{trace_id}")
def query_trace(
    trace_id: str,
    project_id: int | None = None,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Tenant-isolated end-to-end trace lookup (submit -> scheduler -> agent/plugin, O02 + OBS02)."""
    auth_project = _resolve_authorized_project(db, principal, project_id)
    spans = store.get_trace(trace_id=trace_id, project_id=auth_project)
    return {"trace_id": trace_id, "project_id": auth_project, "spans": spans}


@router.get("/alerts")
def query_alerts(
    project_id: int | None = None,
    server_id: int | None = None,
    category: str | None = None,
    limit: int = 100,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    auth_project = _resolve_authorized_project(db, principal, project_id)
    items = store.list_alerts(
        project_id=auth_project,
        server_id=server_id,
        category=category,
        limit=max(1, min(limit, 500)),
    )
    return {"project_id": auth_project, "items": items}


def _heartbeat_gpu_sample(gpu: dict[str, Any]) -> dict[str, Any]:
    """One GPU of an agent heartbeat in the shape of a stored device-health sample."""
    return {
        "device_uuid": gpu.get("uuid") or f"gpu-{gpu.get('index', 0)}",
        "device_name": gpu.get("name"),
        "gpu_util_pct": gpu.get("utilization"),
        "memory_used_mb": gpu.get("memory_used"),
        "memory_total_mb": gpu.get("memory_total"),
        "temperature_c": gpu.get("temperature_c"),
        "power_watts": gpu.get("power_watts"),
        "xid_errors": [],
        "ecc_uncorrected": 0,
        "source": "heartbeat",
    }


@router.get("/hosts/{server_id}/summary")
def host_telemetry_summary(
    server_id: int,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
):
    """Host screen telemetry summary: CPU/RAM/GPU metrics (marking unsupported explicitly), alerts & logs (E3)."""
    server = load_readable(db, principal, SERVERS, server_id)
    if server.project_id is not None:
        require_project_access(db, principal, server.project_id, write=False)
    metrics = server.last_metrics or {}
    has_gpu = bool(server.gpu)
    gpu_samples = store.query_gpu_history(project_id=server.project_id, server_id=server.id, limit=20)
    if not gpu_samples:
        # no OTLP collector feeds the store: the agent's heartbeat sample is the live reading
        gpu_samples = [_heartbeat_gpu_sample(gpu) for gpu in metrics.get("gpus") or []]
    recent_logs = store.query_logs(project_id=server.project_id, server_id=server.id, limit=25)
    recent_alerts = store.list_alerts(project_id=server.project_id, server_id=server.id, limit=25)
    return {
        "server_id": server.id,
        "project_id": server.project_id,
        "name": server.name,
        "status": server.status.value if server.status else "OFFLINE",
        "lifecycle_state": (server.lifecycle_state or NodeLifecycleState.SCHEDULABLE).value,
        "lifecycle_reason": server.lifecycle_reason,
        "metrics": {
            "cpu_percent": metrics.get("cpu_percent", "unsupported"),
            "ram_percent": metrics.get("ram_percent", "unsupported"),
            "gpu": gpu_samples if has_gpu else "unsupported",
        },
        "active_workloads": [w.model_dump() for w in active_workloads(db, [server.id])[server.id]],
        "alerts": recent_alerts,
        "logs": recent_logs,
    }


def get_k8s_event_collector(request: Request):
    from xgpu.telemetry.k8s_events import K8sEventCollector

    collector = getattr(request.app.state, "k8s_event_collector", None)
    if collector is None:
        collector = K8sEventCollector()
        request.app.state.k8s_event_collector = collector
    return collector


class K8sEventIngestSchema(BaseModel):
    cluster_uid: str = Field(min_length=1, max_length=128)
    event_uid: str = Field(min_length=1, max_length=128)
    resource_version: str = Field(min_length=1, max_length=64)
    count: int = Field(default=1, ge=1)
    project_id: int | None = None
    namespace: str = Field(min_length=1, max_length=128)
    involved_kind: str = Field(default="Pod", max_length=64)
    involved_name: str = Field(min_length=1, max_length=255)
    reason: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=8192)
    event_type: str = Field(default="Normal", max_length=32)
    node_name: str | None = Field(default=None, max_length=255)
    job_id: str | None = Field(default=None, max_length=64)
    attempt_id: int | None = None
    operation_id: str | None = Field(default=None, max_length=64)
    trace_id: str | None = Field(default=None, max_length=64)
    collector_id: str | None = Field(default=None, max_length=128)


@router.post("/ingest/k8s-events", status_code=201)
def ingest_k8s_event(
    data: K8sEventIngestSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    collector=Depends(get_k8s_event_collector),
):
    """Ingest Kubernetes events from single active leader with UID/resourceVersion/count deduplication (OBS03)."""
    from xgpu.telemetry.k8s_events import K8sEventRecord

    project_id = _resolve_authorized_project(db, principal, data.project_id)
    rec = K8sEventRecord(
        cluster_uid=data.cluster_uid,
        event_uid=data.event_uid,
        resource_version=data.resource_version,
        count=data.count,
        project_id=project_id,
        namespace=data.namespace,
        involved_kind=data.involved_kind,
        involved_name=data.involved_name,
        reason=data.reason,
        message=data.message,
        event_type=data.event_type,
        node_name=data.node_name,
        job_id=data.job_id,
        attempt_id=data.attempt_id,
        operation_id=data.operation_id,
        trace_id=data.trace_id,
    )
    accepted = collector.ingest(rec, collector_id=data.collector_id)
    return {"accepted": accepted, "event": rec.to_dict()}


@router.get("/timeline")
def correlated_error_timeline(
    project_id: int | None = None,
    job_id: str | None = None,
    attempt_id: int | None = None,
    operation_id: str | None = None,
    trace_id: str | None = None,
    node_name: str | None = None,
    limit: int = 100,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    store: Any = Depends(get_telemetry_store),
    collector=Depends(get_k8s_event_collector),
):
    """Unified correlated Error Timeline separating k8s_events, api_audit, and domain_events (OBS03)."""
    from xgpu.audit.models import AuditEvent

    auth_project = _resolve_authorized_project(db, principal, project_id)
    capped = max(1, min(limit, 200))

    k8s_events = collector.query(
        project_id=auth_project,
        job_id=job_id,
        attempt_id=attempt_id,
        operation_id=operation_id,
        node_name=node_name,
        limit=capped,
    )

    audit_q = db.query(AuditEvent)
    if auth_project is not None:
        audit_q = audit_q.filter(AuditEvent.project_id == auth_project)
    audit_rows = audit_q.order_by(AuditEvent.occurred_at.desc()).limit(capped).all()
    api_audit = [
        {
            "stream": "api_audit",
            "id": r.id,
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_id": r.resource_id,
            "actor_type": r.actor_type,
            "actor_id": r.actor_id,
            "occurred_at": r.occurred_at.isoformat() if r.occurred_at else None,
        }
        for r in audit_rows
    ]

    domain_alerts = store.list_alerts(project_id=auth_project, limit=capped)
    logs = store.query_logs(
        project_id=auth_project,
        trace_id=trace_id,
        operation_id=operation_id,
        limit=capped,
    )
    if job_id is not None:
        logs = [lg for lg in logs if lg.get("job_id") == job_id or (operation_id and lg.get("operation_id") == operation_id)]

    # Distributed trace requires explicit instrumentation — NEVER fabricated from stdout logs (OBS03)
    spans = store.get_trace(trace_id=trace_id, project_id=auth_project) if trace_id else []
    return {
        "project_id": auth_project,
        "cloud_audit_status": "unavailable",
        "streams": {
            "k8s_events": k8s_events,
            "api_audit": api_audit,
            "domain_events": domain_alerts,
        },
        "logs": logs,
        "trace": {
            "trace_id": trace_id,
            "instrumented": len(spans) > 0,
            "spans": spans,
        },
    }
