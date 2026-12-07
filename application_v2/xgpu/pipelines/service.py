"""Pipeline lifecycle: create (submits the first step), advance (reconciler pass), cancel.

A pipeline is a saga of jobs: each step is an ordinary job, submitted when the step before it has
SUCCEEDED, with the params it takes from that job's result (``Workload.chains_from``). A failed or
cancelled step ends the pipeline; the results of the steps that finished are kept (a render stays
useful when its video fails), so there is nothing to compensate.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import ValidationError
from sqlalchemy.orm import Session

from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import JOB_TERMINAL, JobStatus, transition
from xgpu.jobs.models import Job
from xgpu.pipelines.models import Pipeline
from xgpu.storage.base import Storage
from xgpu.workloads.base import Workload, WorkloadError, get_workload
from xgpu.quotas import check_priority

MAX_STEPS = 10
ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING)


def _step_name(index: int, workload_type: str) -> str:
    return f"step {index + 1} ({workload_type})"


def _check_params(workload: Workload, params: dict, bound: set[str], step: str) -> None:
    """Early check of the params the user gave for a later step (its bound params come later)."""
    try:
        workload.params_model.model_validate(params)
    except ValidationError as exc:
        errors = [error for error in exc.errors() if not (error["loc"] and error["loc"][0] in bound)]
        if errors:
            where = ".".join(str(part) for part in errors[0]["loc"]) or "params"
            raise WorkloadError(f"{step}: {where}: {errors[0]['msg']}") from exc


def check_steps(steps: list[dict]) -> None:
    """Every step names a workload, and each later step can follow the one before it."""
    if not 1 <= len(steps) <= MAX_STEPS:
        raise WorkloadError(f"A pipeline has 1 to {MAX_STEPS} steps")
    for index, step in enumerate(steps):
        workload = get_workload(step["workload_type"])
        if index == 0:
            continue
        name = _step_name(index, workload.name)
        previous = steps[index - 1]["workload_type"]
        binding = workload.chains_from.get(previous)
        if binding is None:
            raise WorkloadError(f"{name} cannot follow {previous}")
        given = sorted(set(step["params"]) & set(binding))
        if given:
            raise WorkloadError(f"{name}: {', '.join(given)} comes from the previous step")
        _check_params(workload, step["params"], set(binding), name)


def _submit_step(db: Session, storage: Storage, pipeline: Pipeline, index: int, bound: dict) -> Job:
    step = pipeline.steps[index]
    user = db.get(User, pipeline.user_id)
    job = jobs.submit_job(
        db,
        storage,
        user,
        step["workload_type"],
        {**step["params"], **bound},
        pipeline.priority,
        pipeline_id=pipeline.id,
        pipeline_step=index,
    )
    pipeline.jobs.append(job)  # keep the loaded collection in step with the new row
    return job


def find_submitted(db: Session, user: User, idempotency_key: str) -> Pipeline | None:
    return db.query(Pipeline).filter(Pipeline.user_id == user.id, Pipeline.idempotency_key == idempotency_key).first()


def create_pipeline(
    db: Session,
    storage: Storage,
    user: User,
    steps: list[dict],
    *,
    name: str | None = None,
    priority: int = 0,
    idempotency_key: str | None = None,
) -> Pipeline:
    check_steps(steps)
    check_priority(user, priority)
    pipeline = Pipeline(
        user_id=user.id,
        name=name,
        steps=steps,
        priority=priority,
        status=JobStatus.PENDING,
        idempotency_key=idempotency_key,
    )
    db.add(pipeline)
    db.flush()
    _submit_step(db, storage, pipeline, 0, {})  # the first step is checked in full right away
    return pipeline


def _finish(pipeline: Pipeline, status: JobStatus, now: datetime, error: str | None = None) -> None:
    transition(pipeline, status)
    pipeline.finished_at = now
    pipeline.error = error


def _advance(db: Session, storage: Storage, pipeline: Pipeline, now: datetime) -> None:
    index = pipeline.current_step
    job = pipeline.job_of(index)
    step = _step_name(index, pipeline.steps[index]["workload_type"])
    if job is None:  # its job was deleted
        _finish(pipeline, JobStatus.FAILED, now, f"{step}: job is gone")
    elif job.status == JobStatus.RUNNING:
        transition(pipeline, JobStatus.RUNNING)
    elif job.status == JobStatus.FAILED:
        _finish(pipeline, JobStatus.FAILED, now, f"{step} failed: {job.error}")
    elif job.status == JobStatus.CANCELLED:
        _finish(pipeline, JobStatus.CANCELLED, now)
    elif job.status == JobStatus.SUCCEEDED:
        if index + 1 == len(pipeline.steps):
            pipeline.result = job.result
            _finish(pipeline, JobStatus.SUCCEEDED, now)
            return
        following = get_workload(pipeline.steps[index + 1]["workload_type"])
        try:
            with db.begin_nested():
                _submit_step(db, storage, pipeline, index + 1, following.bind(job))
        except WorkloadError as exc:
            next_step = _step_name(index + 1, following.name)
            _finish(pipeline, JobStatus.FAILED, now, f"{next_step} could not start: {exc}")
            return
        pipeline.current_step = index + 1
        transition(pipeline, JobStatus.RUNNING)


def advance_pipelines(db: Session, storage: Storage, now: datetime) -> list[str]:
    """Reconciler step: move every active pipeline along its current job. Returns finished ids."""
    pipelines = (
        db.query(Pipeline)
        .filter(Pipeline.status.in_(ACTIVE))
        .order_by(Pipeline.created_at)
        .with_for_update(skip_locked=True)
        .limit(200)
        .all()
    )
    finished = []
    for pipeline in pipelines:
        _advance(db, storage, pipeline, now)
        if pipeline.status in JOB_TERMINAL:
            finished.append(pipeline.id)
    return finished


def cancel_pipeline(db: Session, pipeline: Pipeline, now: datetime) -> None:
    if pipeline.status in JOB_TERMINAL:
        return
    job = pipeline.job_of(pipeline.current_step)
    if job is not None:
        jobs.cancel_job(db, job, now)
    _finish(pipeline, JobStatus.CANCELLED, now)
