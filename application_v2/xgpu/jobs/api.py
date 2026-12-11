"""User-facing job API: submit, list, inspect, cancel, follow live events."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_principal, require_principal, resolve_principal
from xgpu.auth.principal import Principal
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import JOBS, can_read, visible
from xgpu.compute.models import Server
from xgpu.db import SessionLocal, get_db
from xgpu.events.outbox import job_topic
from xgpu.idempotency import submit_once
from xgpu.jobs import service
from xgpu.jobs.domain import ATTEMPT_ACTIVE, JOB_TERMINAL, JobStatus
from xgpu.jobs.models import Attempt, Job, Task
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.storage.files import FileSchema, file_page, folder_query
from xgpu.tenancy.service import require_project_access
from xgpu.workloads.base import all_workloads, get_workload

router = APIRouter(tags=["jobs"])


class PlacementConstraintsSchema(BaseModel):
    pool: str | None = Field(default=None, max_length=128)
    fallback_pools: list[str] = Field(default_factory=list, max_length=16)
    region: str | None = Field(default=None, max_length=64)
    workload_kind: str | None = Field(default=None, max_length=32)
    node_selector: dict[str, str] = Field(default_factory=dict)
    accelerator_vendor: str | None = Field(default=None, max_length=64)
    accelerator_models: list[str] = Field(default_factory=list, max_length=16)
    tolerations: list[dict[str, Any]] = Field(default_factory=list, max_length=32)


class JobCreateSchema(BaseModel):
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=-100, le=100)
    placement: PlacementConstraintsSchema | None = None
    project_id: int | None = None
    secret_refs: list[str] = Field(default_factory=list, max_length=32)


class PlacementPlanRequestSchema(BaseModel):
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict)
    placement: PlacementConstraintsSchema | None = None
    project_id: int | None = None


class JobExecutorSchema(BaseModel):
    server_id: int
    server_name: str
    site: str | None = None
    gpu_uuids: list[str] = Field(default_factory=list)
    active: bool = False


class AttemptSchema(BaseModel):
    id: int
    server_id: int | None
    server_name: str | None = None
    server_site: str | None = None
    allocated_gpu_uuids: list[str] = Field(default_factory=list)
    allocated_cpu_cores: float = 0.0
    allocated_ram_mb: int = 0
    status: str
    progress: float
    error: str | None
    assigned_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    model_config = {"from_attributes": True}


class TaskSchema(BaseModel):
    id: int
    index: int
    group_id: int
    rank: int
    spec: dict
    status: str
    attempts: int
    progress: float
    error: str | None
    verifies_task_id: int | None = None  # set for a check task (result verification)
    verification: str | None = None  # verdict on this task's result, see jobs.domain.Verification
    attempt_list: list[AttemptSchema] = []

    model_config = {"from_attributes": True}


class JobSchema(BaseModel):
    id: str
    user_id: int
    project_id: int | None = None
    workload_type: str
    params: dict
    placement: dict | None = None
    secret_refs: list[str] | None = None
    status: str
    priority: int
    error: str | None
    result: dict | None
    progress: float
    pending_reason: str | None = None
    pending_detail: str | None = None
    last_schedule_attempt_at: datetime | None = None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    pipeline_id: str | None = None
    pipeline_step: int | None = None
    sweep_id: str | None = None
    sweep_trial: int | None = None
    executors: list[JobExecutorSchema] = Field(default_factory=list)


class JobDetailSchema(JobSchema):
    tasks: list[TaskSchema]


def _public_params(params: dict) -> dict:
    return {k: v for k, v in (params or {}).items() if not k.startswith("_")}


def _job_pending_summary(job: Job) -> tuple[str | None, str | None, datetime | None]:
    pending_groups = [g for g in job.groups if g.pending_reason is not None]
    last_attempt = max(
        (g.last_schedule_attempt_at for g in job.groups if g.last_schedule_attempt_at is not None),
        default=None,
    )
    if not pending_groups:
        return None, None, last_attempt
    first = pending_groups[0]
    return first.pending_reason, first.pending_detail, last_attempt


def _load_executors_by_job(db: Session, job_ids: list[str]) -> dict[str, list[JobExecutorSchema]]:
    """Batch-load executor summaries for a page of jobs in ONE SQL join (zero lazy N+1 on Task.attempt_list)."""
    if not job_ids:
        return {}
    rows = (
        db.query(
            Task.job_id,
            Attempt.server_id,
            Server.name,
            Server.site,
            Attempt.allocated_gpu_uuids,
            Attempt.status,
        )
        .join(Attempt, Attempt.task_id == Task.id)
        .outerjoin(Server, Server.id == Attempt.server_id)
        .filter(Task.job_id.in_(job_ids), Attempt.server_id.isnot(None))
        .order_by(Attempt.id)
        .all()
    )
    grouped: dict[str, dict[int, dict[str, Any]]] = {jid: {} for jid in job_ids}
    for job_id, sid, server_name, site, gpu_uuids, status in rows:
        if sid is None:
            continue
        by_server = grouped.setdefault(job_id, {})
        entry = by_server.setdefault(
            sid,
            {
                "server_id": sid,
                "server_name": server_name or f"Node #{sid}",
                "site": site,
                "gpu_uuids": [],
                "active": False,
            },
        )
        for uuid in gpu_uuids or []:
            if uuid not in entry["gpu_uuids"]:
                entry["gpu_uuids"].append(uuid)
        if status in ATTEMPT_ACTIVE:
            entry["active"] = True
    return {
        jid: [JobExecutorSchema(**entry) for entry in by_server.values()]
        for jid, by_server in grouped.items()
    }


def _load_servers_for_jobs(db: Session, jobs: list[Job]) -> dict[int, tuple[str, str | None]]:
    """Batch-load ``(name, site)`` for every server referenced by attempts of ``jobs`` (zero N+1)."""
    job_ids = [j.id for j in jobs]
    if not job_ids:
        return {}
    rows = (
        db.query(Server.id, Server.name, Server.site)
        .join(Attempt, Attempt.server_id == Server.id)
        .join(Task, Task.id == Attempt.task_id)
        .filter(Task.job_id.in_(job_ids))
        .distinct()
        .all()
    )
    return {sid: (name, site) for sid, name, site in rows}


def _job_executors(
    job: Job,
    server_lookup: dict[int, tuple[str, str | None]] | None = None,
) -> list[JobExecutorSchema]:
    lookup = server_lookup or {}
    by_server: dict[int, dict[str, Any]] = {}
    for task in job.tasks:
        for attempt in task.attempt_list:
            sid = attempt.server_id
            if sid is None:
                continue
            info = lookup.get(sid)
            if info is None and getattr(attempt, "server", None) is not None:
                info = (attempt.server.name, attempt.server.site)
            server_name, site = info if info is not None else (f"Node #{sid}", None)
            entry = by_server.setdefault(
                sid,
                {
                    "server_id": sid,
                    "server_name": server_name,
                    "site": site,
                    "gpu_uuids": [],
                    "active": False,
                },
            )
            for uuid in attempt.allocated_gpu_uuids or []:
                if uuid not in entry["gpu_uuids"]:
                    entry["gpu_uuids"].append(uuid)
            if attempt.status in ATTEMPT_ACTIVE:
                entry["active"] = True
    return [JobExecutorSchema(**entry) for entry in by_server.values()]


def _serialize_attempt(
    attempt,
    server_lookup: dict[int, tuple[str, str | None]] | None = None,
) -> AttemptSchema:
    sid = attempt.server_id
    server_name: str | None = None
    server_site: str | None = None
    if sid is not None:
        info = (server_lookup or {}).get(sid)
        if info is None and getattr(attempt, "server", None) is not None:
            info = (attempt.server.name, attempt.server.site)
        if info is not None:
            server_name, server_site = info
    return AttemptSchema(
        id=attempt.id,
        server_id=sid,
        server_name=server_name,
        server_site=server_site,
        allocated_gpu_uuids=list(attempt.allocated_gpu_uuids or []),
        allocated_cpu_cores=float(attempt.allocated_cpu_cores or 0.0),
        allocated_ram_mb=int(attempt.allocated_ram_mb or 0),
        status=attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status),
        progress=float(attempt.progress or 0.0),
        error=attempt.error,
        assigned_at=attempt.assigned_at,
        started_at=attempt.started_at,
        finished_at=attempt.finished_at,
    )


def _serialize_task(
    task,
    server_lookup: dict[int, tuple[str, str | None]] | None = None,
) -> TaskSchema:
    return TaskSchema(
        id=task.id,
        index=task.index,
        group_id=task.group_id,
        rank=task.rank,
        spec=task.spec,
        status=task.status.value if hasattr(task.status, "value") else str(task.status),
        attempts=task.attempts,
        progress=float(task.progress or 0.0),
        error=task.error,
        verifies_task_id=task.verifies_task_id,
        verification=(
            task.verification.value
            if hasattr(task.verification, "value")
            else task.verification
        ),
        attempt_list=[_serialize_attempt(a, server_lookup) for a in task.attempt_list],
    )


def _job_payload(
    job: Job,
    server_lookup: dict[int, tuple[str, str | None]] | None = None,
    *,
    executors: list[JobExecutorSchema] | None = None,
) -> dict:
    tasks = [t for t in job.tasks if not t.is_check]  # checks are not part of the job's progress
    progress = sum(t.progress for t in tasks) / len(tasks) if tasks else 0.0
    pending_reason, pending_detail, last_attempt = _job_pending_summary(job)
    return {
        "id": job.id,
        "user_id": job.user_id,
        "project_id": job.project_id,
        "workload_type": job.workload_type,
        "params": _public_params(job.params),
        "placement": job.placement,
        "secret_refs": job.secret_refs,
        "status": job.status.value if hasattr(job.status, "value") else job.status,
        "priority": job.priority,
        "error": job.error,
        "result": job.result,
        "progress": round(progress, 4),
        "pending_reason": pending_reason,
        "pending_detail": pending_detail,
        "last_schedule_attempt_at": last_attempt,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "pipeline_id": job.pipeline_id,
        "pipeline_step": job.pipeline_step,
        "sweep_id": job.sweep_id,
        "sweep_trial": job.sweep_trial,
        "executors": executors if executors is not None else _job_executors(job, server_lookup),
    }


def job_summary(
    job: Job,
    server_lookup: dict[int, tuple[str, str | None]] | None = None,
    *,
    executors: list[JobExecutorSchema] | None = None,
) -> JobSchema:
    return JobSchema(**_job_payload(job, server_lookup, executors=executors))


def _job_summaries_batch(db: Session, jobs: list[Job]) -> list[JobSchema]:
    executors_by_job = _load_executors_by_job(db, [j.id for j in jobs])
    return [job_summary(job, executors=executors_by_job.get(job.id, [])) for job in jobs]


def _detail(job: Job, db: Session | None = None) -> JobDetailSchema:
    lookup = _load_servers_for_jobs(db, [job]) if db is not None else None
    return JobDetailSchema(
        **_job_payload(job, lookup),
        tasks=[_serialize_task(t, lookup) for t in job.tasks],
    )


def _backing_user(principal: Principal):
    if principal.user is None:
        raise HTTPException(status_code=403, detail="Service account has no backing user owner")
    return principal.user


@router.get("/workloads")
def list_workloads(principal: Principal = Depends(get_current_principal)):
    """Workload types; ``chains_from`` says which workloads each can follow in a pipeline and
    which of its params it takes from that workload's result."""
    return [
        {
            "name": w.name,
            "description": w.description,
            "params_schema": w.params_model.model_json_schema(),
            "chains_from": w.chains_from,
        }
        for w in all_workloads()
        if not w.internal
    ]


@router.post("/jobs/placement-plan")
def placement_plan(
    data: PlacementPlanRequestSchema,
    principal: Principal = Depends(require_principal("jobs:submit")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Dry-run placement evaluation for a prospective job without persisting anything (S04)."""
    from xgpu.scheduling.planner import plan_job_placement
    from xgpu.workloads.base import WorkloadError

    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    require_project_access(db, principal, target_project_id, write=True)
    user = _backing_user(principal)
    try:
        return plan_job_placement(
            db,
            storage,
            user,
            workload_type=data.workload_type,
            raw_params=data.params,
            placement=data.placement.model_dump(exclude_none=True) if data.placement else None,
        )
    except WorkloadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/jobs", response_model=JobDetailSchema, status_code=201)
def create_job(
    data: JobCreateSchema,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, max_length=128),
    principal: Principal = Depends(require_principal("jobs:submit")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Submit a job. With an ``Idempotency-Key`` header a retried request (e.g. after a dropped
    connection) returns the job created by the first one, with status 200 instead of 201."""
    from xgpu.telemetry.tracing import get_trace_context, record_span

    started_at = time.perf_counter()
    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    require_project_access(db, principal, target_project_id, write=True)
    user = _backing_user(principal)
    placement_dict = data.placement.model_dump(exclude_none=True) if data.placement else None
    job = submit_once(
        db,
        response,
        idempotency_key,
        lambda key: service.find_submitted(db, user, key),
        lambda: service.submit_job(
            db,
            storage,
            user,
            data.workload_type,
            data.params,
            data.priority,
            idempotency_key,
            placement=placement_dict,
            project_id=target_project_id,
            secret_refs=data.secret_refs,
            actor=principal,
        ),
    )
    trace_ctx = get_trace_context()
    if trace_ctx is not None and response.status_code != 200:
        record_span(
            getattr(request.app.state, "telemetry_store", None),
            trace_id=trace_ctx.trace_id,
            span_id=trace_ctx.span_id,
            parent_span_id=trace_ctx.parent_span_id,
            service="xgpu-backend",
            name="api.submit_job",
            project_id=job.project_id,
            status="OK",
            attributes={"job_id": job.id, "workload_type": job.workload_type},
            duration_ms=(time.perf_counter() - started_at) * 1000.0,
        )
    return _detail(job, db)


@router.get("/jobs", response_model=Page[JobSchema])
def list_jobs(
    params: PageParams = Depends(),
    status: JobStatus | None = None,
    project_id: int | None = None,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    if project_id is not None:
        require_project_access(db, principal, project_id, write=False)
    query = visible(db, principal, JOBS, project_id=project_id)
    if status:
        query = query.filter(Job.status == status)
    return paginate(
        query,
        params,
        Job.created_at.desc(),
        present_batch=lambda items: _job_summaries_batch(db, items),
    )


@router.get("/jobs/{job_id}", response_model=JobDetailSchema)
def get_job(
    job_id: str,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    return _detail(load_readable(db, principal, JOBS, job_id), db)


@router.get("/jobs/{job_id}/placement")
def get_job_placement(
    job_id: str,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    """Structured explanation of why a job's groups are pending, plus a live dry-run plan (S04)."""
    from xgpu.scheduling.planner import explain_job_placement

    job = load_readable(db, principal, JOBS, job_id)
    return explain_job_placement(db, job)


@router.post("/jobs/{job_id}/cancel", response_model=JobDetailSchema)
def cancel_job(
    job_id: str,
    principal: Principal = Depends(require_principal("jobs:cancel")),
    db: Session = Depends(get_db),
):
    job = load_editable(db, principal, JOBS, job_id, for_update=True)
    service.cancel_job(db, job, datetime.utcnow())
    db.commit()
    return _detail(job, db)


@router.get("/jobs/{job_id}/attempts/{attempt_id}/log")
def attempt_log(
    job_id: str,
    attempt_id: int,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Presigned link to the full log of a finished attempt (the job details show only the tail)."""
    job = load_readable(db, principal, JOBS, job_id)
    if not any(attempt.id == attempt_id for task in job.tasks for attempt in task.attempt_list):
        raise HTTPException(status_code=404, detail="Attempt not found")
    key = service.attempt_log_key(job, attempt_id)
    if key not in storage.list(key):
        raise HTTPException(status_code=404, detail="The node has not uploaded this log (yet)")
    return {"url": storage.presign_get(key)}


@router.post("/jobs/{job_id}/transfer-refresh")
def refresh_job_transfer_links(
    job_id: str,
    principal: Principal = Depends(require_principal("transfer:refresh")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Re-mint presigned output download links from the published manifest (ignoring failed retry attempts)."""
    from xgpu.workloads.outputs import read_published_manifest

    job = load_readable(db, principal, JOBS, job_id)
    prefix = get_workload(job.workload_type).output_prefix(job)
    manifest = read_published_manifest(storage, job) if prefix else None
    if manifest is not None and manifest.get("files"):
        keys = [entry["key"] for entry in manifest["files"] if entry.get("key")]
    elif prefix:
        attempts_root = prefix.rstrip("/") + "/attempts/"
        keys = [key for key in storage.list(prefix) if not key.startswith(attempts_root)]
    else:
        keys = []
    return {
        "job_id": job.id,
        "project_id": job.project_id,
        "manifest_backed": manifest is not None,
        "files": [{"key": key, "url": storage.presign_get(key)} for key in keys],
    }


@router.get("/jobs/{job_id}/logs")
def job_logs(
    job_id: str,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Structured log summary across job attempts (tail + presigned full log URL when uploaded)."""
    job = load_readable(db, principal, JOBS, job_id)
    attempts = sorted(
        (attempt for task in job.tasks for attempt in task.attempt_list),
        key=lambda a: a.id,
    )
    items = []
    for attempt in attempts:
        key = service.attempt_log_key(job, attempt.id)
        log_url = storage.presign_get(key) if key in storage.list(key) else None
        items.append(
            {
                "attempt_id": attempt.id,
                "task_id": attempt.task_id,
                "status": attempt.status.value,
                "log_tail": list(attempt.log_tail or []),
                "log_url": log_url,
            }
        )
    latest_tail = items[-1]["log_tail"] if items else []
    return {"job_id": job.id, "status": job.status.value, "attempts": items, "log_tail": latest_tail}


@router.get("/jobs/{job_id}/outputs/manifest")
def job_outputs_manifest(
    job_id: str,
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Published manifest of accepted output files per task attempt (immune to stale/late retries)."""
    from xgpu.workloads.outputs import read_published_manifest

    job = load_readable(db, principal, JOBS, job_id)
    prefix = get_workload(job.workload_type).output_prefix(job)
    if prefix is None:
        raise HTTPException(status_code=404, detail="This workload stores no output files")
    manifest = read_published_manifest(storage, job)
    if manifest is None:
        raise HTTPException(status_code=404, detail="Output manifest has not been published yet")
    return {
        **manifest,
        "files": [
            {**entry, "url": storage.presign_get(entry["key"])}
            for entry in manifest["files"]
        ],
    }


@router.get("/jobs/{job_id}/outputs", response_model=Page[FileSchema])
def job_outputs(
    job_id: str,
    params: PageParams = Depends(),
    folder: str = folder_query(),
    principal: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Files the job produced (all of them, or those in ``folder``, e.g. ``labels/``), in name
    order, each with a presigned download link. When an accepted manifest is published, only
    files from accepted attempts are returned (late uploads from lost retries are ignored)."""
    from xgpu.pagination import page_of
    from xgpu.workloads.outputs import read_published_manifest

    job = load_readable(db, principal, JOBS, job_id)
    prefix = get_workload(job.workload_type).output_prefix(job)
    if prefix is None:
        raise HTTPException(status_code=404, detail="This workload stores no output files")
    manifest = read_published_manifest(storage, job)
    if manifest is not None and manifest["files"]:
        matched = sorted(
            (entry for entry in manifest["files"] if not folder or entry["name"].startswith(folder)),
            key=lambda e: e["name"],
        )
        return page_of(matched, params, lambda e: {"name": e["name"], "url": storage.presign_get(e["key"])})
    return file_page(storage, prefix, folder, params)


@router.websocket("/jobs/{job_id}/events")
async def job_events(websocket: WebSocket, job_id: str, token: str = Query(...)):
    """Live job events. Enforces Principal scopes (jobs:read) and strict project tenant isolation (G01/G03)."""
    db = SessionLocal()
    try:
        principal = resolve_principal(token, db)
        if principal is None:
            await websocket.close(code=4401, reason="Invalid or expired token")
            return
        if not principal.has_scope("jobs:read"):
            await websocket.close(code=4403, reason="Credential lacks jobs:read scope")
            return
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            await websocket.close(code=4404, reason="Job not found")
            return
        if not can_read(db, principal, job, JOBS):
            await websocket.close(code=4403, reason="Not enough permissions")
            return
        # Subscribe before taking the snapshot, so nothing published in between is lost.
        subscription = websocket.app.state.bus.subscribe(job_topic(job_id))
        snapshot = _detail(job).model_dump(mode="json")
        finished = job.status in JOB_TERMINAL
    finally:
        db.close()

    try:
        await websocket.accept()
        await websocket.send_json({"type": "job.snapshot", "job": snapshot})
        if finished:
            await websocket.close()
            return
        async for event in subscription:
            await websocket.send_json(event)
            if event.get("type") in {"job.succeeded", "job.failed", "job.cancelled"}:
                await websocket.close()
                return
    except WebSocketDisconnect:
        return
    finally:
        subscription.close()
