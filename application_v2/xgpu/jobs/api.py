"""User-facing job API: submit, list, inspect, cancel, follow live events."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import JOBS, can_read, visible
from xgpu.db import SessionLocal, get_db
from xgpu.events.outbox import job_topic
from xgpu.idempotency import submit_once
from xgpu.identity.models import User
from xgpu.pagination import Page, PageParams, paginate
from xgpu.identity.service import verify_token
from xgpu.jobs import service
from xgpu.jobs.domain import JOB_TERMINAL, JobStatus
from xgpu.jobs.models import Job
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.workloads.base import all_workloads, get_workload

router = APIRouter(tags=["jobs"])


class JobCreateSchema(BaseModel):
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=0, ge=-100, le=100)


class AttemptSchema(BaseModel):
    id: int
    server_id: int | None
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
    workload_type: str
    params: dict
    status: str
    priority: int
    error: str | None
    result: dict | None
    progress: float
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    pipeline_id: str | None = None
    pipeline_step: int | None = None


class JobDetailSchema(JobSchema):
    tasks: list[TaskSchema]


def _public_params(params: dict) -> dict:
    return {k: v for k, v in (params or {}).items() if not k.startswith("_")}


def _job_payload(job: Job) -> dict:
    tasks = [t for t in job.tasks if not t.is_check]  # checks are not part of the job's progress
    progress = sum(t.progress for t in tasks) / len(tasks) if tasks else 0.0
    return {
        "id": job.id,
        "user_id": job.user_id,
        "workload_type": job.workload_type,
        "params": _public_params(job.params),
        "status": job.status.value if hasattr(job.status, "value") else job.status,
        "priority": job.priority,
        "error": job.error,
        "result": job.result,
        "progress": round(progress, 4),
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "pipeline_id": job.pipeline_id,
        "pipeline_step": job.pipeline_step,
    }


def job_summary(job: Job) -> JobSchema:
    return JobSchema(**_job_payload(job))


def _detail(job: Job) -> JobDetailSchema:
    return JobDetailSchema(**_job_payload(job), tasks=[TaskSchema.model_validate(t) for t in job.tasks])


@router.get("/workloads")
def list_workloads(current_user: User = Depends(get_current_active_user)):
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
    ]


@router.post("/jobs", response_model=JobDetailSchema, status_code=201)
def create_job(
    data: JobCreateSchema,
    response: Response,
    idempotency_key: str | None = Header(default=None, max_length=128),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Submit a job. With an ``Idempotency-Key`` header a retried request (e.g. after a dropped
    connection) returns the job created by the first one, with status 200 instead of 201."""
    job = submit_once(
        db,
        response,
        idempotency_key,
        lambda key: service.find_submitted(db, current_user, key),
        lambda: service.submit_job(
            db, storage, current_user, data.workload_type, data.params, data.priority, idempotency_key
        ),
    )
    return _detail(job)


@router.get("/jobs", response_model=Page[JobSchema])
def list_jobs(
    params: PageParams = Depends(),
    status: JobStatus | None = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = visible(db, current_user, JOBS)
    if status:
        query = query.filter(Job.status == status)
    return paginate(query, params, Job.created_at.desc(), job_summary)


@router.get("/jobs/{job_id}", response_model=JobDetailSchema)
def get_job(job_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    return _detail(load_readable(db, current_user, JOBS, job_id))


@router.post("/jobs/{job_id}/cancel", response_model=JobDetailSchema)
def cancel_job(job_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    job = load_editable(db, current_user, JOBS, job_id, for_update=True)
    service.cancel_job(db, job, datetime.utcnow())
    db.commit()
    return _detail(job)


@router.get("/jobs/{job_id}/attempts/{attempt_id}/log")
def attempt_log(
    job_id: str,
    attempt_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Presigned link to the full log of a finished attempt (the job details show only the tail)."""
    job = load_readable(db, current_user, JOBS, job_id)
    if not any(attempt.id == attempt_id for task in job.tasks for attempt in task.attempt_list):
        raise HTTPException(status_code=404, detail="Attempt not found")
    key = service.attempt_log_key(job, attempt_id)
    if key not in storage.list(key):
        raise HTTPException(status_code=404, detail="The node has not uploaded this log (yet)")
    return {"url": storage.presign_get(key)}


class OutputFileSchema(BaseModel):
    name: str  # path under the job's output prefix, e.g. "labels/coco_000000_000024.json"
    url: str  # presigned download link


@router.get("/jobs/{job_id}/outputs", response_model=Page[OutputFileSchema])
def job_outputs(
    job_id: str,
    params: PageParams = Depends(),
    folder: str = Query(default="", max_length=200, pattern=r"^([A-Za-z0-9_-][A-Za-z0-9_.-]*/)*$"),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Files the job produced (all of them, or those in ``folder``, e.g. ``labels/``), in name
    order, each with a presigned download link."""
    job = load_readable(db, current_user, JOBS, job_id)
    prefix = get_workload(job.workload_type).output_prefix(job)
    if prefix is None:
        raise HTTPException(status_code=404, detail="This workload stores no output files")
    keys = storage.list(prefix + folder)
    page = keys[(params.page - 1) * params.limit : params.page * params.limit]
    return {
        "page": params.page,
        "limit": params.limit,
        "total_count": len(keys),
        "items": [{"name": key[len(prefix) :], "url": storage.presign_get(key)} for key in page],
    }


@router.websocket("/jobs/{job_id}/events")
async def job_events(websocket: WebSocket, job_id: str, token: str = Query(...)):
    """Live job events. Browsers cannot set headers on websockets, so the user token is a query param."""
    db = SessionLocal()
    try:
        user = verify_token(token, db)
        if not user or not user.is_active or user.is_banned:
            await websocket.close(code=4401, reason="Invalid or expired token")
            return
        job = db.query(Job).filter(Job.id == job_id).first()
        if not job:
            await websocket.close(code=4404, reason="Job not found")
            return
        if not can_read(db, user, job, JOBS):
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
