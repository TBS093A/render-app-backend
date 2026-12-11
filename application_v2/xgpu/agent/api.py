"""Agent protocol (v1): nodes pull work with heartbeats, so they work behind NAT without inbound ports.

    PUT  /agent/v1/self                     resources, capabilities, site, labels, address
    POST /agent/v1/heartbeat                renews leases; returns new assignments and attempts to stop
    POST /agent/v1/attempts/{id}/events     status / progress / log lines of one attempt

Auth: ``Authorization: Bearer <server token>`` (the token returned by POST /servers).
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.admission.images import ImageAdmissionDenied, ImageAdmissionMode, check_image_admission
from xgpu.auth.deps import get_current_server
from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.models import Server, ServerStatus
from xgpu.compute.runtime_state import extract_gpu_samples_from_metrics, fetch_active_workloads_by_server
from xgpu.config import get_settings
from xgpu.db import get_db
from xgpu.events.outbox import emit, server_topic
from xgpu.jobs import service
from xgpu.jobs.domain import ATTEMPT_ACTIVE, AttemptStatus, InvalidTransition
from xgpu.jobs.models import Attempt, Task
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.workloads.base import AssignmentContext, get_workload

router = APIRouter(prefix="/agent/v1", tags=["agent"])


class AgentSelfSchema(BaseModel):
    gpu: list[dict[str, Any]] | None = None
    cpu: dict[str, Any] | None = None
    ram: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    site: str | None = None
    labels: dict[str, str] | None = None
    # how the other nodes of the site reach this one (an overlay IP or host name); gangs need it
    address: str | None = Field(default=None, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9.:-]*$")


class HeartbeatSchema(BaseModel):
    running_attempt_ids: list[int] = Field(default_factory=list)
    metrics: dict[str, Any] | None = None


class AttemptEventSchema(BaseModel):
    status: Literal["RUNNING", "SUCCEEDED", "FAILED", "CHECKPOINT_SAVED"] | None = None
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    log_lines: list[str] | None = Field(default=None, max_length=1000)
    error: str | None = Field(default=None, max_length=10_000)
    ready: bool | None = None


class AgentShutdownSchema(BaseModel):
    grace_seconds: int = Field(default=60, ge=0, le=3600)
    reason: str | None = Field(default="controlled agent shutdown", max_length=500)


def _mark_alive(server: Server, now: datetime) -> None:
    server.last_heartbeat_at = now
    server.status = ServerStatus.ONLINE


@router.get("/status")
def agent_node_status(
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    """Live node summary and active workloads for desktop tray / agent inspection."""
    active = fetch_active_workloads_by_server(db, [server.id]).get(server.id, [])
    return {
        "server_id": server.id,
        "name": server.name,
        "status": server.status.value if hasattr(server.status, "value") else str(server.status),
        "lifecycle_state": (server.lifecycle_state or NodeLifecycleState.SCHEDULABLE).value,
        "site": server.site,
        "tasks_limit": server.tasks_limit,
        "last_heartbeat_at": server.last_heartbeat_at.isoformat() if server.last_heartbeat_at else None,
        "last_metrics": server.last_metrics,
        "active_workloads": [w.model_dump(mode="json") for w in active],
    }


@router.put("/self")
def update_self(
    data: AgentSelfSchema,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    if data.gpu is not None:
        server.gpu = data.gpu
    if data.cpu is not None:
        server.cpu = data.cpu
    if data.ram is not None:
        server.ram = data.ram
    server.capabilities = sorted(set(data.capabilities))
    if data.site:
        server.site = data.site
    if data.address is not None:
        server.address = data.address
    if data.labels is not None:
        server.labels = data.labels
    _mark_alive(server, datetime.utcnow())
    emit(db, server_topic(server.id), "server.online", server_id=server.id)
    db.commit()
    return {
        "server_id": server.id,
        "status": server.status,
        "capabilities": server.capabilities,
        "site": server.site,
        "tasks_limit": server.tasks_limit,
    }


def _build_assignment(db: Session, attempt: Attempt, storage: Storage):
    task = attempt.task
    job = task.job
    workload = get_workload(job.workload_type)
    peers = (
        db.query(Attempt)
        .join(Task, Task.id == Attempt.task_id)
        .filter(Task.group_id == task.group_id, Attempt.status.in_(list(ATTEMPT_ACTIVE)))
        .order_by(Task.rank)
        .all()
    )
    assignment = workload.build_assignment(
        AssignmentContext(job=job, task=task, attempt=attempt, peers=peers, storage=storage)
    )
    if (
        not task.is_check
        and assignment.outputs
        and assignment.outputs.get("prefix")
        and not assignment.outputs.get("sync_dirs")
    ):
        from xgpu.workloads.outputs import attempt_output_prefix

        iso_prefix = attempt_output_prefix(assignment.outputs["prefix"], attempt.id)
        assignment.outputs = {
            **assignment.outputs,
            "prefix": iso_prefix,
            "upload": storage.presign_post(iso_prefix),
        }
    return job, task, workload, assignment


def _assignment_payload(db: Session, attempt: Attempt, storage: Storage) -> dict:
    job, task, workload, assignment = _build_assignment(db, attempt, storage)
    settings = get_settings()
    check_image_admission(
        db,
        mode=ImageAdmissionMode.parse(settings.image_admission),
        image=assignment.image,
        project_id=job.project_id,
        user_supplied=workload.user_supplied_image,
    )
    req = workload.requirements(workload.parse(job.params))
    payload = {
        "protocol_version": 2,
        "attempt_id": attempt.id,
        "job_id": job.id,
        "task_id": task.id,
        "workload_type": job.workload_type,
        "rank": task.rank,
        "group_size": task.group.size,
        "lease_seconds": settings.lease_seconds,
        "presign_expires_in_seconds": settings.presign_seconds,
        # Full declarative requirements (backward-compatible with v1 agents reading gpu / min_gpu_memory_mb)
        "requirements": req.to_wire(),
        # Exact reserved hardware devices and CPU/RAM limits assigned by the scheduler (R02)
        "allocation": {
            "gpu_uuids": list(attempt.allocated_gpu_uuids or []),
            "cpu_cores": float(attempt.allocated_cpu_cores or 0.0),
            "ram_mb": int(attempt.allocated_ram_mb or 0),
        },
        # the whole container output, uploaded by the agent before it reports the final status
        "log": {"upload": storage.presign_put(service.attempt_log_key(job, attempt.id))},
        **asdict(assignment),
    }
    if attempt.traceparent:
        payload["traceparent"] = attempt.traceparent
    return payload


@router.post("/heartbeat")
def heartbeat(
    data: HeartbeatSchema,
    request: Request,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    import logging

    settings = get_settings()
    now = datetime.utcnow()
    _mark_alive(server, now)
    gpu_samples = []
    if data.metrics is not None:
        server.last_metrics = data.metrics
        emit(db, server_topic(server.id), "server.metrics", server_id=server.id, metrics=data.metrics)
        gpu_samples = extract_gpu_samples_from_metrics(server, data.metrics, sampled_at=now)

    running_ids = set(data.running_attempt_ids)
    reported, busy = {}, set()
    if running_ids:
        # An attempt locked by a request changing its job (lock order: job first) is skipped,
        # not waited for: its lease is renewed by the next heartbeat.
        reported = {
            a.id: a
            for a in db.query(Attempt)
            .filter(Attempt.id.in_(running_ids))
            .order_by(Attempt.id)
            .with_for_update(skip_locked=True)
            .all()
        }
        missing = running_ids - set(reported)
        if missing:
            busy = {row.id for row in db.query(Attempt.id).filter(Attempt.id.in_(missing))}
    stop = []
    checkpoints = []
    lease_until = now + timedelta(seconds=settings.lease_seconds)
    for attempt_id in sorted(running_ids - busy):
        attempt = reported.get(attempt_id)
        if attempt is None or attempt.server_id != server.id or attempt.status not in ATTEMPT_ACTIVE:
            stop.append(attempt_id)  # cancelled, lost, reassigned or unknown: the node must stop it
        else:
            attempt.lease_expires_at = lease_until
            if attempt.status == AttemptStatus.CHECKPOINT_REQUESTED:
                remaining_s = (
                    max(0, int((attempt.checkpoint_deadline_at - now).total_seconds()))
                    if attempt.checkpoint_deadline_at is not None
                    else 0
                )
                checkpoints.append(
                    {
                        "attempt_id": attempt.id,
                        "grace_seconds": remaining_s,
                        "deadline_at": (
                            attempt.checkpoint_deadline_at.isoformat()
                            if attempt.checkpoint_deadline_at is not None
                            else None
                        ),
                        "reason": attempt.checkpoint_reason or "checkpoint requested",
                    }
                )

    pending = (
        db.query(Attempt)
        .filter(Attempt.server_id == server.id, Attempt.status == AttemptStatus.ASSIGNED)
        .order_by(Attempt.id)
        .all()
    )
    assignments = []
    for attempt in pending:
        if attempt.id in running_ids:
            continue
        attempt.lease_expires_at = lease_until
        try:
            assignments.append(_assignment_payload(db, attempt, storage))
        except ImageAdmissionDenied as exc:  # SEC08: never hand the node an unadmitted image
            service.fail_attempt(db, storage, attempt, now, f"admission denied: {exc}")
    server_id = server.id
    project_id = server.project_id
    lifecycle_value = (server.lifecycle_state or NodeLifecycleState.SCHEDULABLE).value
    tasks_limit = server.tasks_limit
    db.commit()

    # Best-effort telemetry persistence AFTER lease commit so observability issues never break heartbeats.
    if gpu_samples:
        telemetry_store = getattr(request.app.state, "telemetry_store", None)
        if telemetry_store is not None:
            try:
                telemetry_store.record_gpu_samples(
                    server_id=server_id,
                    project_id=project_id,
                    samples=gpu_samples,
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "Failed to record heartbeat GPU telemetry for server %s", server_id, exc_info=True
                )

    return {
        "assignments": assignments,
        "cancel": stop,
        "checkpoint": checkpoints,
        "lifecycle_state": lifecycle_value,
        "heartbeat_interval_seconds": max(1, settings.lease_seconds // 4),
        # the owner can change it at any time (PUT /servers/{id}); agents size their slots by it
        "tasks_limit": tasks_limit,
    }


def _lock_leased_attempt(db: Session, server: Server, attempt_id: int, now: datetime) -> Attempt:
    """Lock an attempt and verify it belongs to ``server``, is active, and holds a valid lease."""
    attempt = service.lock_attempt(db, attempt_id)
    if attempt is None or attempt.server_id != server.id:
        raise HTTPException(status_code=404, detail="Attempt not found")
    if attempt.status not in ATTEMPT_ACTIVE:
        raise HTTPException(status_code=409, detail=f"Attempt is no longer active ({attempt.status.value})")
    if attempt.lease_expires_at is None or attempt.lease_expires_at <= now:
        raise HTTPException(status_code=409, detail="Attempt lease has expired")
    return attempt


@router.post("/attempts/{attempt_id}/transfer-refresh")
def refresh_transfer_credentials(
    attempt_id: int,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Re-mint short-lived presigned transfer URLs/policies for an active, leased attempt (T01).

    Refuses attempts owned by another node (404), non-active attempts (409), or attempts whose
    lease has already expired (409).
    """
    now = datetime.utcnow()
    attempt = _lock_leased_attempt(db, server, attempt_id, now)
    job, _task, _workload, assignment = _build_assignment(db, attempt, storage)
    settings = get_settings()
    _mark_alive(server, now)
    db.commit()
    return {
        "attempt_id": attempt.id,
        "expires_in_seconds": settings.presign_seconds,
        "inputs": assignment.inputs,
        "outputs": assignment.outputs,
        "log": {"upload": storage.presign_put(service.attempt_log_key(job, attempt.id))},
    }


@router.post("/attempts/{attempt_id}/secrets")
def resolve_attempt_secrets(
    attempt_id: int,
    request: Request,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    """Resolve ONLY the project-scoped secret_refs declared on this active, leased attempt's job (G04).

    Always returns the latest rotated version for each authorized secret and writes an immutable,
    value-free audit event.
    """
    from xgpu.audit.service import record_audit

    now = datetime.utcnow()
    attempt = _lock_leased_attempt(db, server, attempt_id, now)
    job = attempt.task.job
    secret_names = list(job.secret_refs or [])
    if not secret_names or job.project_id is None:
        return {"attempt_id": attempt.id, "secrets": {}}

    store = request.app.state.secret_store
    resolved_payload: dict[str, dict[str, Any]] = {}
    versions_read: dict[str, int] = {}
    secret_values: list[str] = []
    for name in secret_names:
        resolved = store.resolve_latest(db, project_id=job.project_id, name=name)
        if resolved is None:
            raise HTTPException(status_code=404, detail=f"Authorized secret '{name}' is no longer available")
        resolved_payload[name] = {
            "version": resolved.version,
            "kind": resolved.kind.value,
            "value": resolved.value,
        }
        versions_read[name] = resolved.version
        secret_values.append(resolved.value)

    record_audit(
        db,
        actor=("agent", f"server:{server.id}"),
        action="secret.accessed_by_attempt",
        resource_type="attempt",
        resource_id=attempt.id,
        project_id=job.project_id,
        after={"job_id": job.id, "secret_versions": versions_read},
        secret_values=secret_values,
        now=now,
    )
    _mark_alive(server, now)
    db.commit()
    return {"attempt_id": attempt.id, "secrets": resolved_payload}


@router.post("/attempts/{attempt_id}/events")
def attempt_event(
    attempt_id: int,
    event: AttemptEventSchema,
    request: Request,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    from xgpu.telemetry.tracing import new_span_id, parse_traceparent, record_span

    attempt = service.lock_attempt(db, attempt_id)
    if attempt is None or attempt.server_id != server.id:
        raise HTTPException(status_code=404, detail="Attempt not found")
    if attempt.status not in ATTEMPT_ACTIVE:
        return {"accepted": False, "stop": True, "status": attempt.status}

    now = datetime.utcnow()
    _mark_alive(server, now)
    job = attempt.task.job
    job_id = job.id
    project_id = job.project_id
    task_id = attempt.task_id
    attempt_tp_raw = attempt.traceparent
    started_at = attempt.started_at or now
    try:
        if (
            event.status == "RUNNING"
            or event.ready is True
            or (event.status is None and attempt.status == AttemptStatus.ASSIGNED)
        ):
            service.start_attempt(db, attempt, now, get_settings().lease_seconds)
            started_at = attempt.started_at or started_at
        service.report_progress(db, attempt, event.progress, event.log_lines)
        if attempt.ready_at is None and (
            event.ready is True
            or any(str(line).lstrip().startswith("Ready (") for line in (event.log_lines or ()))
        ):
            attempt.ready_at = now
        if event.status == "SUCCEEDED":
            service.complete_attempt(db, storage, attempt, now)
        elif event.status == "FAILED":
            service.fail_attempt(db, storage, attempt, now, event.error or "failed on node")
        elif event.status == "CHECKPOINT_SAVED":
            service.complete_checkpoint_preemption(db, attempt, now, hard_stop=False)
    except InvalidTransition as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()

    if event.status in ("SUCCEEDED", "FAILED"):
        attempt_tp = parse_traceparent(attempt_tp_raw)
        req_tp = parse_traceparent(request.headers.get("traceparent"))
        trace_id: str | None = None
        span_id: str | None = None
        parent_span_id: str | None = None
        if attempt_tp is not None:
            trace_id = attempt_tp[0]
            parent_span_id = attempt_tp[1]
            if req_tp is not None and req_tp[0] == trace_id and req_tp[1] != parent_span_id:
                span_id = req_tp[1]
            else:
                span_id = new_span_id()
        elif req_tp is not None:
            trace_id = req_tp[0]
            span_id = req_tp[1]
        if trace_id is not None and span_id is not None:
            duration_ms = max(0.0, (now - started_at).total_seconds() * 1000.0)
            record_span(
                getattr(request.app.state, "telemetry_store", None),
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
                service="xgpu-agent",
                name="agent.execute",
                project_id=project_id,
                status="OK" if event.status == "SUCCEEDED" else "ERROR",
                attributes={
                    "job_id": job_id,
                    "task_id": task_id,
                    "attempt_id": attempt.id,
                    "server_id": server.id,
                },
                started_at=started_at,
                duration_ms=round(duration_ms, 3),
            )
    return {"accepted": True, "stop": attempt.status not in ATTEMPT_ACTIVE, "status": attempt.status}


@router.post("/shutdown")
def agent_controlled_shutdown(
    data: AgentShutdownSchema = AgentShutdownSchema(),
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    """Controlled agent stop (S05): blocks new placements and requests graceful checkpoints instead of
    immediately failing/restarting all running attempts."""
    now = datetime.utcnow()
    reason = data.reason or "controlled agent shutdown"
    active = (
        db.query(Attempt)
        .filter(Attempt.server_id == server.id, Attempt.status.in_(list(ATTEMPT_ACTIVE)))
        .order_by(Attempt.id)
        .with_for_update()
        .all()
    )
    checkpoint_ids: list[int] = []
    for attempt in active:
        outcome = service.request_graceful_preemption(
            db, attempt, now, reason, grace_seconds=data.grace_seconds
        )
        if outcome in ("checkpoint_requested", "already_requested"):
            checkpoint_ids.append(attempt.id)

    # Preserve QUARANTINED if already quarantined; otherwise move into DRAINING or MAINTENANCE.
    current = server.lifecycle_state or NodeLifecycleState.SCHEDULABLE
    if current != NodeLifecycleState.QUARANTINED:
        target = NodeLifecycleState.DRAINING if checkpoint_ids else NodeLifecycleState.MAINTENANCE
        server.lifecycle_state = target
        server.lifecycle_reason = reason
        server.lifecycle_updated_at = now
        server.drain_deadline_at = now + timedelta(seconds=data.grace_seconds) if checkpoint_ids else None
        emit(
            db,
            server_topic(server.id),
            "server.lifecycle_changed",
            server_id=server.id,
            previous_state=current.value,
            lifecycle_state=target.value,
            reason=reason,
        )
    db.commit()
    return {
        "server_id": server.id,
        "lifecycle_state": (server.lifecycle_state or NodeLifecycleState.SCHEDULABLE).value,
        "checkpoint_attempt_ids": checkpoint_ids,
        "grace_seconds": data.grace_seconds,
    }
