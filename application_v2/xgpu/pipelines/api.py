"""User-facing pipeline API: submit linear or DAG steps, list, inspect, cancel."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import principal_user, require_principal
from xgpu.auth.principal import Principal
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import PIPELINES, visible
from xgpu.db import get_db
from xgpu.idempotency import submit_once
from xgpu.jobs.api import JobSchema, job_summary
from xgpu.jobs.domain import JobStatus
from xgpu.pagination import Page, PageParams, paginate
from xgpu.pipelines import service
from xgpu.pipelines.models import Pipeline
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.tenancy.service import resolve_target_project

router = APIRouter(tags=["pipelines"])


class StepSpec(BaseModel):
    id: str | None = Field(default=None, max_length=64, description="Optional DAG step identifier")
    workload_type: str
    params: dict[str, Any] = Field(default_factory=dict)
    depends_on: list[str] | None = Field(default=None, description="Upstream DAG step ids (enables DAG mode)")
    bindings: dict[str, str] | None = Field(
        default=None, description="Optional param bindings: {'param': 'upstream_step_id.result_key'}"
    )
    error_policy: Literal["FAIL_PIPELINE", "CONTINUE_ON_ERROR"] = "FAIL_PIPELINE"


class PipelineCreateSchema(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    steps: list[StepSpec] = Field(min_length=1, max_length=service.MAX_STEPS)
    priority: int = Field(default=0, ge=-100, le=100)
    project_id: int | None = Field(default=None, description="Owning project; its steps use the project's budget")


class StepSchema(StepSpec):
    index: int
    job: JobSchema | None  # None until the step has started


class PipelineSchema(BaseModel):
    id: str
    user_id: int
    project_id: int | None = None
    name: str | None
    mode: str = "linear"
    status: str
    current_step: int
    priority: int
    error: str | None
    result: dict | None
    created_at: datetime
    finished_at: datetime | None
    steps: list[StepSchema]


def _present(pipeline: Pipeline) -> PipelineSchema:
    steps = []
    for index, step in enumerate(pipeline.steps):
        job = pipeline.job_of(index)
        steps.append(StepSchema(**step, index=index, job=job_summary(job) if job else None))
    return PipelineSchema(
        id=pipeline.id,
        user_id=pipeline.user_id,
        project_id=pipeline.project_id,
        name=pipeline.name,
        mode=pipeline.mode or "linear",
        status=JobStatus(pipeline.status).value,
        current_step=pipeline.current_step,
        priority=pipeline.priority,
        error=pipeline.error,
        result=pipeline.result,
        created_at=pipeline.created_at,
        finished_at=pipeline.finished_at,
        steps=steps,
    )


@router.post("/pipelines", response_model=PipelineSchema, status_code=201)
def create_pipeline(
    data: PipelineCreateSchema,
    response: Response,
    idempotency_key: str | None = Header(default=None, max_length=128),
    actor: Principal = Depends(require_principal("jobs:submit")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Run steps sequentially (linear mode) or as an acyclic dependency graph (DAG mode when
    steps specify ``id`` or ``depends_on``). Ready root steps start as real jobs right away."""
    project_id = resolve_target_project(db, actor, data.project_id)
    user = principal_user(actor)
    pipeline = submit_once(
        db,
        response,
        idempotency_key,
        lambda key: service.find_submitted(db, user, key),
        lambda: service.create_pipeline(
            db,
            storage,
            user,
            [step.model_dump(exclude_none=True) for step in data.steps],
            name=data.name,
            priority=data.priority,
            idempotency_key=idempotency_key,
            project_id=project_id,
        ),
    )
    return _present(pipeline)


@router.get("/pipelines", response_model=Page[PipelineSchema])
def list_pipelines(
    params: PageParams = Depends(),
    status: JobStatus | None = None,
    actor: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    query = visible(db, actor, PIPELINES)
    if status:
        query = query.filter(Pipeline.status == status)
    return paginate(query, params, Pipeline.created_at.desc(), _present)


@router.get("/pipelines/{pipeline_id}", response_model=PipelineSchema)
def get_pipeline(
    pipeline_id: str,
    actor: Principal = Depends(require_principal("jobs:read")),
    db: Session = Depends(get_db),
):
    return _present(load_readable(db, actor, PIPELINES, pipeline_id))


@router.post("/pipelines/{pipeline_id}/cancel", response_model=PipelineSchema)
def cancel_pipeline(
    pipeline_id: str,
    actor: Principal = Depends(require_principal("jobs:cancel")),
    db: Session = Depends(get_db),
):
    pipeline = load_editable(db, actor, PIPELINES, pipeline_id, for_update=True)
    service.cancel_pipeline(db, pipeline, datetime.utcnow())
    db.commit()
    return _present(pipeline)
