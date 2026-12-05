"""User-facing sweep API: one workload over a grid (or list) of params, list, inspect, cancel."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import SWEEPS, visible
from xgpu.db import get_db
from xgpu.idempotency import submit_once
from xgpu.identity.models import User
from xgpu.jobs.api import JobSchema, job_summary
from xgpu.jobs.domain import JobStatus
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.sweeps import service
from xgpu.sweeps.models import Sweep

router = APIRouter(tags=["sweeps"])


class ObjectiveSchema(BaseModel):
    metric: str = Field(
        min_length=1, max_length=200, description="Result key of the trial jobs (dotted when nested) or duration_seconds"
    )
    goal: Literal["min", "max"]


class SweepCreateSchema(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict, description="Params every trial shares")
    grid: dict[str, list[Any]] | None = Field(default=None, description="Values per param: every combination is a trial")
    trials: list[dict[str, Any]] | None = Field(default=None, description="Explicit overrides, one trial each")
    objective: ObjectiveSchema | None = None
    max_parallel: int = Field(default=4, ge=1, le=50)
    priority: int = Field(default=0, ge=-100, le=100)


class TrialSchema(BaseModel):
    index: int
    overrides: dict[str, Any]
    job: JobSchema | None  # None until the trial has started


class SweepSchema(BaseModel):
    id: str
    user_id: int
    name: str | None
    workload_type: str
    status: str
    objective: ObjectiveSchema | None
    max_parallel: int
    priority: int
    error: str | None
    result: dict | None
    created_at: datetime
    finished_at: datetime | None
    trials: list[TrialSchema]


def _present(sweep: Sweep) -> SweepSchema:
    trials = []
    for index, trial in enumerate(sweep.trials):
        job = sweep.job_of(index)
        trials.append(TrialSchema(index=index, overrides=trial["overrides"], job=job_summary(job) if job else None))
    return SweepSchema(
        id=sweep.id,
        user_id=sweep.user_id,
        name=sweep.name,
        workload_type=sweep.workload_type,
        status=JobStatus(sweep.status).value,
        objective=sweep.objective,
        max_parallel=sweep.max_parallel,
        priority=sweep.priority,
        error=sweep.error,
        result=sweep.result,
        created_at=sweep.created_at,
        finished_at=sweep.finished_at,
        trials=trials,
    )


@router.post("/sweeps", response_model=SweepSchema, status_code=201)
def create_sweep(
    data: SweepCreateSchema,
    response: Response,
    idempotency_key: str | None = Header(default=None, max_length=128),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Run ``workload_type`` once per trial: ``params`` with each point of ``grid`` (every
    combination of the values) or with each of ``trials``. Every trial is checked now; at most
    ``max_parallel`` run at once. With an ``objective`` the result names the best trial."""
    sweep = submit_once(
        db,
        response,
        idempotency_key,
        lambda key: service.find_submitted(db, current_user, key),
        lambda: service.create_sweep(
            db,
            storage,
            current_user,
            data.workload_type,
            data.params,
            grid=data.grid,
            trials=data.trials,
            objective=data.objective.model_dump() if data.objective else None,
            max_parallel=data.max_parallel,
            name=data.name,
            priority=data.priority,
            idempotency_key=idempotency_key,
        ),
    )
    return _present(sweep)


@router.get("/sweeps", response_model=Page[SweepSchema])
def list_sweeps(
    params: PageParams = Depends(),
    status: JobStatus | None = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = visible(db, current_user, SWEEPS)
    if status:
        query = query.filter(Sweep.status == status)
    return paginate(query, params, Sweep.created_at.desc(), _present)


@router.get("/sweeps/{sweep_id}", response_model=SweepSchema)
def get_sweep(sweep_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    return _present(load_readable(db, current_user, SWEEPS, sweep_id))


@router.post("/sweeps/{sweep_id}/cancel", response_model=SweepSchema)
def cancel_sweep(sweep_id: str, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    sweep = load_editable(db, current_user, SWEEPS, sweep_id, for_update=True)
    service.cancel_sweep(db, sweep, datetime.utcnow())
    db.commit()
    return _present(sweep)
