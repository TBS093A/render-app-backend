"""User-facing job API: submit, list, inspect, cancel, follow live events."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.policy import readable_group_ids
from xgpu.db import SessionLocal, get_db
from xgpu.events.outbox import job_topic
from xgpu.groups.models import GroupJob
from xgpu.identity.models import User
from xgpu.identity.service import verify_token
from xgpu.jobs import service
from xgpu.jobs.domain import JOB_TERMINAL, JobStatus
from xgpu.jobs.models import Job
from xgpu.workloads.base import WorkloadError, all_workloads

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


class JobDetailSchema(JobSchema):
    tasks: list[TaskSchema]


class JobListSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: list[JobSchema]


def _public_params(params: dict) -> dict:
    return {k: v for k, v in (params or {}).items() if not k.startswith("_")}


def _job_payload(job: Job) -> dict:
    tasks = job.tasks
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
    }


def _detail(job: Job) -> JobDetailSchema:
    return JobDetailSchema(**_job_payload(job), tasks=[TaskSchema.model_validate(t) for t in job.tasks])


def _can_read(db: Session, user: User, job: Job) -> bool:
    if user.is_admin or job.user_id == user.id:
        return True
    group_ids = readable_group_ids(db, user.id)
    if not group_ids:
        return False
    return (
        db.query(GroupJob).filter(GroupJob.job_id == job.id, GroupJob.group_id.in_(group_ids)).first() is not None
    )


def _get_readable(db: Session, user: User, job_id: str) -> Job:
    job = db.query(Job).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not _can_read(db, user, job):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return job


@router.get("/workloads")
def list_workloads(current_user: User = Depends(get_current_active_user)):
    return [
        {"name": w.name, "description": w.description, "params_schema": w.params_model.model_json_schema()}
        for w in all_workloads()
    ]


@router.post("/jobs", response_model=JobDetailSchema, status_code=201)
def create_job(data: JobCreateSchema, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    try:
        job = service.submit_job(db, current_user, data.workload_type, data.params, data.priority)
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    db.refresh(job)
    return _detail(job)


@router.get("/jobs", response_model=JobListSchema)
def list_jobs(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0, le=100),
    status: JobStatus | None = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(Job)
    if not current_user.is_admin:
        query = query.filter(Job.user_id == current_user.id)
    if status:
        query = query.filter(Job.status == status)
    total = query.count()
    jobs = query.order_by(Job.created_at.desc()).offset((page - 1) * limit).limit(limit).all()
    return JobListSchema(page=page, limit=limit, total_count=total, items=[JobSchema(**_job_payload(j)) for j in jobs])


@router.get("/jobs/{job_id}", response_model=JobDetailSchema)
def get_job(job_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    return _detail(_get_readable(db, current_user, job_id))


@router.post("/jobs/{job_id}/cancel", response_model=JobDetailSchema)
def cancel_job(job_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    job = db.query(Job).filter(Job.id == job_id).with_for_update().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if not (current_user.is_admin or job.user_id == current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    service.cancel_job(db, job, datetime.utcnow())
    db.commit()
    return _detail(job)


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
        if not _can_read(db, user, job):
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
