"""User-facing sweep & adaptive HPO API: grid, explicit list, or adaptive TPE/Random + ASHA."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import principal_user, require_principal
from xgpu.auth.principal import Principal
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import SWEEPS, visible
from xgpu.db import get_db
from xgpu.idempotency import submit_once
from xgpu.jobs.api import JobSchema, job_summary
from xgpu.jobs.domain import JobStatus
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.sweeps import service
from xgpu.sweeps.models import Sweep
from xgpu.tenancy.service import resolve_target_project
from xgpu.workloads.base import WorkloadError

router = APIRouter(tags=["sweeps"])


class ObjectiveSchema(BaseModel):
    metric: str = Field(
        min_length=1, max_length=200, description="Result key of the trial jobs (dotted when nested) or duration_seconds"
    )
    goal: Literal["min", "max"]


class ParamDimSchema(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["float", "log_float", "int", "categorical"]
    low: float | None = None
    high: float | None = None
    choices: list[Any] = Field(default_factory=list)
    when_param: str | None = None
    when_value: Any = None


class AshaPrunerConfigSchema(BaseModel):
    min_step: int = Field(default=1, ge=1)
    reduction_factor: int = Field(default=2, ge=2, le=8)
    min_trials_at_rung: int = Field(default=3, ge=2, le=50)


class SweepCreateSchema(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict, description="Params every trial shares")
    grid: dict[str, list[Any]] | None = Field(default=None, description="Values per param: every combination is a trial")
    trials: list[dict[str, Any]] | None = Field(default=None, description="Explicit overrides, one trial each")
    search_space: list[ParamDimSchema] | None = Field(
        default=None, description="Adaptive HPO parameter space (enables TPE/Random + ASHA)"
    )
    strategy: Literal["tpe", "random"] = "tpe"
    max_trials: int | None = Field(default=None, ge=1, le=service.MAX_TRIALS)
    seed: int = 42
    n_startup_trials: int = Field(default=2, ge=1, le=20)
    pruner: AshaPrunerConfigSchema | None = None
    objective: ObjectiveSchema | None = None
    max_parallel: int = Field(default=4, ge=1, le=50)
    priority: int = Field(default=0, ge=-100, le=100)
    project_id: int | None = Field(default=None, description="Owning project; its trials use the project's budget")


class TrialMetricReportSchema(BaseModel):
    step: int = Field(ge=1)
    value: float


class TrialSchema(BaseModel):
    index: int
    overrides: dict[str, Any]
    job: JobSchema | None  # None until the trial has started


class SweepSchema(BaseModel):
    id: str
    user_id: int
    project_id: int | None = None
    name: str | None
    workload_type: str
    status: str
    objective: ObjectiveSchema | None
    search_config: dict[str, Any] | None = None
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
        project_id=sweep.project_id,
        name=sweep.name,
        workload_type=sweep.workload_type,
        status=JobStatus(sweep.status).value,
        objective=sweep.objective,
        search_config=sweep.search_config,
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
    actor: Principal = Depends(require_principal("jobs:submit")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Run ``workload_type`` over a ``grid``, explicit ``trials``, or an adaptive ``search_space``
    (TPE/Random + ASHA pruning). Real worker jobs run up to ``max_parallel`` at once."""
    project_id = resolve_target_project(db, actor, data.project_id)
    user = principal_user(actor)
    sweep = submit_once(
        db,
        response,
        idempotency_key,
        lambda key: service.find_submitted(db, user, key),
        lambda: service.create_sweep(
            db,
            storage,
            user,
            data.workload_type,
            data.params,
            grid=data.grid,
            trials=data.trials,
            search_space=[d.model_dump() for d in data.search_space] if data.search_space is not None else None,
            strategy=data.strategy,
            max_trials=data.max_trials,
            seed=data.seed,
            n_startup_trials=data.n_startup_trials,
            pruner=data.pruner.model_dump() if data.pruner is not None else None,
            objective=data.objective.model_dump() if data.objective else None,
            max_parallel=data.max_parallel,
            name=data.name,
            priority=data.priority,
            idempotency_key=idempotency_key,
            project_id=project_id,
        ),
    )
    return _present(sweep)


@router.get("/sweeps", response_model=Page[SweepSchema])
def list_sweeps(
    params: PageParams = Depends(),
    status: JobStatus | None = None,
    actor: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    query = visible(db, actor, SWEEPS)
    if status:
        query = query.filter(Sweep.status == status)
    return paginate(query, params, Sweep.created_at.desc(), _present)


@router.get("/sweeps/{sweep_id}", response_model=SweepSchema)
def get_sweep(
    sweep_id: str, actor: Principal = Depends(require_principal("jobs:read")), db: Session = Depends(get_db)
):
    return _present(load_readable(db, actor, SWEEPS, sweep_id))


@router.post("/sweeps/{sweep_id}/trials/{trial_index}/metrics")
def report_trial_metric(
    sweep_id: str,
    trial_index: int,
    data: TrialMetricReportSchema,
    actor: Principal = Depends(require_principal("jobs:submit")),
    db: Session = Depends(get_db),
):
    """Report an intermediate metric for a running HPO trial and run ASHA pruning."""
    sweep = load_editable(db, actor, SWEEPS, sweep_id, for_update=True)
    try:
        outcome = service.report_trial_metric(
            db, sweep, trial_index, step=data.step, value=data.value, now=datetime.utcnow()
        )
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return outcome


@router.post("/sweeps/{sweep_id}/cancel", response_model=SweepSchema)
def cancel_sweep(
    sweep_id: str, actor: Principal = Depends(require_principal("jobs:cancel")), db: Session = Depends(get_db)
):
    sweep = load_editable(db, actor, SWEEPS, sweep_id, for_update=True)
    service.cancel_sweep(db, sweep, datetime.utcnow())
    db.commit()
    return _present(sweep)
