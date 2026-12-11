"""Pipeline lifecycle: linear sagas AND persistent DAG pipelines (fan-out, fan-in, restart-safe).

- **Linear mode** (default when steps omit ``id``/``depends_on``): steps run sequentially; each step
  receives bound params from the previous step via ``Workload.chains_from``.
- **DAG mode** (Review #6 / P01): steps declare ``id`` and ``depends_on`` (plus optional explicit
  ``bindings`` and ``error_policy``). Validated acyclic via ``xgpu.pipelines.dag.DagPipelineRunner``.
  Every ready step is launched as a real ``Job`` row and full state is persisted in PostgreSQL so
  reconciler restarts resume without losing progress or duplicating steps.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import JOB_TERMINAL, JobStatus, transition
from xgpu.jobs.models import Job
from xgpu.pipelines.dag import (
    ComponentVersion,
    DagCycleError,
    DagPipelineRunner,
    DagStepSpec,
    StepErrorPolicy,
)
from xgpu.pipelines.models import Pipeline
from xgpu.quotas import check_priority
from xgpu.storage.base import Storage
from xgpu.workloads.base import Workload, WorkloadError, get_workload

MAX_STEPS = 20
ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING)
_DUMMY_DIGEST = "sha256:" + "0" * 64


def _step_name(index: int, workload_type: str, step_id: str | None = None) -> str:
    label = f"step {index + 1}" if not step_id else f"step {step_id!r}"
    return f"{label} ({workload_type})"


def _check_params(workload: Workload, params: dict, bound: set[str], step: str) -> None:
    """Early check of the params the user gave for a later step (its bound params come later)."""
    try:
        workload.params_model.model_validate(params)
    except ValidationError as exc:
        errors = [error for error in exc.errors() if not (error["loc"] and error["loc"][0] in bound)]
        if errors:
            where = ".".join(str(part) for part in errors[0]["loc"]) or "params"
            raise WorkloadError(f"{step}: {where}: {errors[0]['msg']}") from exc


def is_dag_steps(steps: list[dict]) -> bool:
    return any(step.get("id") is not None or step.get("depends_on") is not None for step in steps)


def _normalize_dag_steps(steps: list[dict]) -> list[dict]:
    normalized: list[dict] = []
    seen: set[str] = set()
    for index, raw in enumerate(steps):
        step_id = str(raw.get("id") or f"step_{index}").strip()
        if not step_id or step_id in seen:
            raise WorkloadError(f"Duplicate or empty DAG step id {step_id!r}", status_code=422)
        seen.add(step_id)
        deps = list(raw.get("depends_on") or [])
        policy = str(raw.get("error_policy") or StepErrorPolicy.FAIL_PIPELINE.value)
        if policy not in (StepErrorPolicy.FAIL_PIPELINE.value, StepErrorPolicy.CONTINUE_ON_ERROR.value):
            raise WorkloadError(f"Unsupported error_policy {policy!r}", status_code=422)
        normalized.append(
            {
                "id": step_id,
                "workload_type": raw["workload_type"],
                "params": dict(raw.get("params") or {}),
                "depends_on": deps,
                "bindings": dict(raw.get("bindings") or {}),
                "error_policy": policy,
            }
        )
    return normalized


def check_dag_steps(steps: list[dict]) -> list[dict]:
    """Validate DAG topology (acyclic, known deps) and per-step workload params."""
    if not 1 <= len(steps) <= MAX_STEPS:
        raise WorkloadError(f"A pipeline has 1 to {MAX_STEPS} steps")
    normalized = _normalize_dag_steps(steps)
    by_id = {s["id"]: s for s in normalized}

    # Validate acyclicity and dependency existence using the pure domain DAG engine (P01)
    dag_specs = [
        DagStepSpec(
            step_id=s["id"],
            component=ComponentVersion(component_id=s["workload_type"], version="1", image_digest=_DUMMY_DIGEST),
            depends_on=tuple(s["depends_on"]),
            params=s["params"],
            error_policy=StepErrorPolicy(s["error_policy"]),
        )
        for s in normalized
    ]
    try:
        DagPipelineRunner(dag_specs)
    except DagCycleError as exc:
        raise WorkloadError(str(exc), status_code=422) from exc

    for index, step in enumerate(normalized):
        workload = get_workload(step["workload_type"])
        name = _step_name(index, workload.name, step["id"])
        bound_keys = set(step["bindings"].keys())
        for param_name, expr in step["bindings"].items():
            if not isinstance(expr, str) or "." not in expr:
                raise WorkloadError(f"{name}: binding {param_name!r} must have form '<step_id>.<result_key>'")
            dep_id = expr.split(".", 1)[0]
            if dep_id not in step["depends_on"]:
                raise WorkloadError(f"{name}: binding {param_name!r} references {dep_id!r} which is not in depends_on")
        for dep_id in step["depends_on"]:
            dep_workload = by_id[dep_id]["workload_type"]
            chain = workload.chains_from.get(dep_workload)
            if chain:
                bound_keys.update(chain.keys())
        if step["depends_on"]:
            _check_params(workload, step["params"], bound_keys, name)
    return normalized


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
        project_id=pipeline.project_id,
    )
    pipeline.jobs.append(job)  # keep the loaded collection in step with the new row
    return job


def _lookup_dotted(data: dict | None, path: str) -> Any:
    cur: Any = data or {}
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            raise WorkloadError(f"upstream result has no key {path!r}")
        cur = cur[part]
    return cur


def _resolve_dag_bindings(pipeline: Pipeline, step: dict, index_by_id: dict[str, int]) -> dict[str, Any]:
    workload = get_workload(step["workload_type"])
    bound: dict[str, Any] = {}
    for dep_id in step["depends_on"]:
        parent_job = pipeline.job_of(index_by_id[dep_id])
        if parent_job is None:
            continue
        if parent_job.workload_type in workload.chains_from:
            for k, v in workload.bind(parent_job).items():
                if k not in step["params"]:
                    bound[k] = v
    for target_param, expr in (step.get("bindings") or {}).items():
        dep_id, dotted_key = expr.split(".", 1)
        parent_job = pipeline.job_of(index_by_id[dep_id])
        if parent_job is None:
            raise WorkloadError(f"upstream step {dep_id!r} has no job")
        bound[target_param] = _lookup_dotted(parent_job.result, dotted_key)
    return bound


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
    project_id: int | None = None,
) -> Pipeline:
    check_priority(user, priority)
    dag_mode = is_dag_steps(steps)
    if dag_mode:
        stored_steps = check_dag_steps(steps)
        dag_state = {
            "steps": {s["id"]: {"status": "PENDING", "job_id": None, "error": None} for s in stored_steps},
        }
    else:
        check_steps(steps)
        stored_steps = [{"workload_type": s["workload_type"], "params": dict(s.get("params") or {})} for s in steps]
        dag_state = None

    pipeline = Pipeline(
        user_id=user.id,
        project_id=project_id,
        name=name,
        steps=stored_steps,
        mode="dag" if dag_mode else "linear",
        dag_state=dag_state,
        priority=priority,
        status=JobStatus.PENDING,
        idempotency_key=idempotency_key,
    )
    db.add(pipeline)
    db.flush()

    if dag_mode:
        # Submit all root steps (fan-out) immediately as real Jobs
        for index, step in enumerate(stored_steps):
            if not step["depends_on"]:
                job = _submit_step(db, storage, pipeline, index, {})
                dag_state["steps"][step["id"]] = {"status": JobStatus(job.status).value, "job_id": job.id, "error": None}
        pipeline.dag_state = dict(dag_state)
    else:
        _submit_step(db, storage, pipeline, 0, {})  # the first step is checked in full right away
    return pipeline


def _finish(pipeline: Pipeline, status: JobStatus, now: datetime, error: str | None = None) -> None:
    transition(pipeline, status)
    pipeline.finished_at = now
    pipeline.error = error


def _advance_dag(db: Session, storage: Storage, pipeline: Pipeline, now: datetime) -> None:
    """Reconcile a persistent DAG pipeline from DB state (restart-safe, fan-out & fan-in)."""
    steps = list(pipeline.steps)
    index_by_id = {s["id"]: i for i, s in enumerate(steps)}
    prev_state = (pipeline.dag_state or {}).get("steps", {})
    step_states: dict[str, dict[str, Any]] = {}

    fatal_error: str | None = None
    cancelled_seen = False

    # 1. Reconcile live job statuses from PostgreSQL
    for index, step in enumerate(steps):
        sid = step["id"]
        job = pipeline.job_of(index)
        if job is not None:
            st = JobStatus(job.status).value
            err = job.error
            step_states[sid] = {"status": st, "job_id": job.id, "error": err, "result": job.result}
            if st == JobStatus.FAILED.value and step.get("error_policy") != StepErrorPolicy.CONTINUE_ON_ERROR.value:
                fatal_error = fatal_error or f"{_step_name(index, step['workload_type'], sid)} failed: {err}"
            elif st == JobStatus.CANCELLED.value:
                cancelled_seen = True
        else:
            existing = prev_state.get(sid) or {}
            step_states[sid] = {
                "status": existing.get("status", "PENDING"),
                "job_id": None,
                "error": existing.get("error"),
                "result": existing.get("result"),
            }

    if fatal_error or cancelled_seen:
        for job in pipeline.jobs:
            if job.status in ACTIVE:
                jobs.cancel_job(db, job, now)
        pipeline.dag_state = {"steps": step_states}
        pipeline.result = {"mode": "dag", "steps": step_states}
        _finish(pipeline, JobStatus.FAILED if fatal_error else JobStatus.CANCELLED, now, fatal_error)
        return

    # 2. Propagate skips for CONTINUE_ON_ERROR failures and launch every ready step as a real Job
    for index, step in enumerate(steps):
        sid = step["id"]
        if step_states[sid]["status"] != "PENDING":
            continue
        dep_statuses = [step_states[d]["status"] for d in step["depends_on"]]
        if any(st in (JobStatus.FAILED.value, "SKIPPED") for st in dep_statuses):
            step_states[sid]["status"] = "SKIPPED"
            continue
        if all(st == JobStatus.SUCCEEDED.value for st in dep_statuses):
            try:
                bound = _resolve_dag_bindings(pipeline, step, index_by_id)
                with db.begin_nested():
                    job = _submit_step(db, storage, pipeline, index, bound)
                step_states[sid] = {"status": JobStatus(job.status).value, "job_id": job.id, "error": None, "result": None}
            except WorkloadError as exc:
                step_states[sid]["status"] = JobStatus.FAILED.value
                step_states[sid]["error"] = str(exc)
                if step.get("error_policy") != StepErrorPolicy.CONTINUE_ON_ERROR.value:
                    for active_job in pipeline.jobs:
                        if active_job.status in ACTIVE:
                            jobs.cancel_job(db, active_job, now)
                    pipeline.dag_state = {"steps": step_states}
                    pipeline.result = {"mode": "dag", "steps": step_states}
                    _finish(
                        pipeline,
                        JobStatus.FAILED,
                        now,
                        f"{_step_name(index, step['workload_type'], sid)} could not start: {exc}",
                    )
                    return

    terminal = {JobStatus.SUCCEEDED.value, JobStatus.FAILED.value, JobStatus.CANCELLED.value, "SKIPPED"}
    completed_count = sum(1 for s in step_states.values() if s["status"] in terminal)
    pipeline.current_step = min(completed_count, max(0, len(steps) - 1))
    pipeline.dag_state = {"steps": step_states}
    pipeline.result = {"mode": "dag", "steps": step_states}

    if any(
        s["status"] in (JobStatus.RUNNING.value, JobStatus.SUCCEEDED.value)
        for s in step_states.values()
    ) and pipeline.status == JobStatus.PENDING:
        transition(pipeline, JobStatus.RUNNING)

    if all(s["status"] in terminal for s in step_states.values()):
        _finish(pipeline, JobStatus.SUCCEEDED, now)


def _advance(db: Session, storage: Storage, pipeline: Pipeline, now: datetime) -> None:
    if pipeline.mode == "dag":
        _advance_dag(db, storage, pipeline, now)
        return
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
    """Reconciler step: move every active pipeline (linear or DAG) forward. Returns finished ids."""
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
    if pipeline.mode == "dag":
        for job in pipeline.jobs:
            if job.status in ACTIVE:
                jobs.cancel_job(db, job, now)
    else:
        job = pipeline.job_of(pipeline.current_step)
        if job is not None:
            jobs.cancel_job(db, job, now)
    _finish(pipeline, JobStatus.CANCELLED, now)
