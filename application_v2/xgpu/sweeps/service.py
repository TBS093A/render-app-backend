"""Sweep lifecycle: create (checks every trial, submits the first ones), advance (reconciler pass),
cancel.

A sweep runs one workload with many parameter sets. The trials are the base params with each
point of a grid (the cartesian product of the values given per param) or with each of an
explicit list of overrides. Every trial is checked like a job at creation, so a typo fails the
request instead of the 37th job. At most ``max_parallel`` trials run at once; a finished trial
makes room for the next. When every trial has finished, the sweep SUCCEEDED if at least one did
(failed trials are part of the answer: e.g. out of memory at that batch size) and its result
lists every trial with its metric and the best one by the objective.

Metrics come from the trial jobs: a key of the job's result (dotted for nested values, e.g.
``metrics.eval_loss``) or ``duration_seconds`` (the job's wall time, for benchmarks).
"""

from __future__ import annotations

import itertools
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import JOB_TERMINAL, JobStatus, transition
from xgpu.jobs.models import Job
from xgpu.storage.base import Storage
from xgpu.sweeps.models import Sweep
from xgpu.workloads.base import WorkloadError, get_workload
from xgpu.quotas import check_priority

MAX_TRIALS = 100
DURATION = "duration_seconds"
ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING)


def expand(base: dict, grid: dict[str, list] | None, overrides: list[dict] | None) -> list[dict]:
    """Trials as [{"overrides", "params"}]: one per grid point, or one per explicit override."""
    if bool(grid) == bool(overrides):
        raise WorkloadError("Give either a grid or a list of trials")
    if grid:
        if any(not isinstance(values, list) or not values for values in grid.values()):
            raise WorkloadError("Every grid param needs a non-empty list of values")
        count = 1
        for values in grid.values():
            count *= len(values)
        if count > MAX_TRIALS:
            raise WorkloadError(f"The grid has {count} points; a sweep has at most {MAX_TRIALS} trials")
        names = list(grid)
        points = [dict(zip(names, values)) for values in itertools.product(*grid.values())]
    else:
        if len(overrides) > MAX_TRIALS:
            raise WorkloadError(f"A sweep has at most {MAX_TRIALS} trials")
        points = [dict(point) for point in overrides]
    return [{"overrides": point, "params": {**base, **point}} for point in points]


def check_objective(objective: dict | None) -> None:
    if objective is None:
        return
    if not isinstance(objective.get("metric"), str) or not objective["metric"]:
        raise WorkloadError("objective.metric names a result key (or duration_seconds)")
    if objective.get("goal") not in ("min", "max"):
        raise WorkloadError("objective.goal is min or max")


def metric(job: Job, name: str) -> float | None:
    """A trial's metric: the job's wall time or a numeric (possibly nested) key of its result."""
    if name == DURATION:
        if job.started_at and job.finished_at:
            return (job.finished_at - job.started_at).total_seconds()
        return None
    value: Any = job.result or {}
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def summary(sweep: Sweep) -> dict:
    """Every trial with its job, status and metric; the best trial by the objective."""
    objective = sweep.objective
    start_errors = (sweep.result or {}).get("start_errors", {})
    rows = []
    for index, trial in enumerate(sweep.trials):
        job = sweep.job_of(index)
        row = {"trial": index, "overrides": trial["overrides"], "job_id": job.id if job else None}
        if job is not None:
            row["status"] = JobStatus(job.status).value
            if objective:
                row["metric"] = metric(job, objective["metric"])
        elif str(index) in start_errors:
            row["status"], row["error"] = JobStatus.FAILED.value, start_errors[str(index)]
        else:
            row["status"] = "WAITING"
        rows.append(row)
    best = None
    if objective:
        scored = [row for row in rows if row["status"] == JobStatus.SUCCEEDED.value and row.get("metric") is not None]
        if scored:
            pick = min if objective["goal"] == "min" else max
            best = pick(scored, key=lambda row: row["metric"])
    return {
        "trials": rows,
        "best": best,
        "succeeded": sum(row["status"] == JobStatus.SUCCEEDED.value for row in rows),
        "failed": sum(row["status"] == JobStatus.FAILED.value for row in rows),
        "start_errors": start_errors,
    }


def find_submitted(db: Session, user: User, idempotency_key: str) -> Sweep | None:
    return db.query(Sweep).filter(Sweep.user_id == user.id, Sweep.idempotency_key == idempotency_key).first()


def create_sweep(
    db: Session,
    storage: Storage,
    user: User,
    workload_type: str,
    params: dict,
    *,
    grid: dict[str, list] | None = None,
    trials: list[dict] | None = None,
    objective: dict | None = None,
    max_parallel: int = 4,
    name: str | None = None,
    priority: int = 0,
    idempotency_key: str | None = None,
) -> Sweep:
    workload = get_workload(workload_type)
    expanded = expand(params, grid, trials)
    check_objective(objective)
    check_priority(user, priority)
    for index, trial in enumerate(expanded):
        try:
            workload.validate(db, user, trial["params"])
        except WorkloadError as exc:
            raise WorkloadError(f"trial {index + 1} {trial['overrides']}: {exc}", exc.status_code) from exc
    sweep = Sweep(
        user_id=user.id,
        name=name,
        workload_type=workload.name,
        trials=expanded,
        objective=objective,
        max_parallel=max_parallel,
        submitted=0,
        priority=priority,
        status=JobStatus.PENDING,
        idempotency_key=idempotency_key,
    )
    db.add(sweep)
    db.flush()
    _fill(db, storage, sweep)
    return sweep


def _submit_trial(db: Session, storage: Storage, sweep: Sweep, index: int) -> None:
    user = db.get(User, sweep.user_id)
    try:
        with db.begin_nested():
            job = jobs.submit_job(
                db,
                storage,
                user,
                sweep.workload_type,
                sweep.trials[index]["params"],
                sweep.priority,
                sweep_id=sweep.id,
                sweep_trial=index,
            )
    except WorkloadError as exc:  # e.g. an input deleted since the sweep was created
        result = dict(sweep.result or {})
        result["start_errors"] = {**result.get("start_errors", {}), str(index): str(exc)}
        sweep.result = result
        return
    sweep.jobs.append(job)  # keep the loaded collection in step with the new row


def _fill(db: Session, storage: Storage, sweep: Sweep) -> None:
    """Submit trials while fewer than ``max_parallel`` are active."""
    active = sum(job.status in ACTIVE for job in sweep.jobs)
    while sweep.submitted < len(sweep.trials) and active < sweep.max_parallel:
        _submit_trial(db, storage, sweep, sweep.submitted)
        if sweep.job_of(sweep.submitted) is not None:
            active += 1
        sweep.submitted += 1


def _finish(sweep: Sweep, status: JobStatus, now: datetime, error: str | None = None) -> None:
    transition(sweep, status)
    sweep.finished_at = now
    sweep.error = error


def _advance(db: Session, storage: Storage, sweep: Sweep, now: datetime) -> None:
    _fill(db, storage, sweep)
    if any(job.status == JobStatus.RUNNING for job in sweep.jobs):
        transition(sweep, JobStatus.RUNNING)
    done = sweep.submitted == len(sweep.trials) and all(job.status in JOB_TERMINAL for job in sweep.jobs)
    sweep.result = summary(sweep)
    if not done:
        return
    if sweep.result["succeeded"]:
        _finish(sweep, JobStatus.SUCCEEDED, now)
    else:
        _finish(sweep, JobStatus.FAILED, now, "every trial failed")


def advance_sweeps(db: Session, storage: Storage, now: datetime) -> list[str]:
    """Reconciler step: submit waiting trials and finish sweeps whose trials all ended."""
    sweeps = (
        db.query(Sweep)
        .filter(Sweep.status.in_(ACTIVE))
        .order_by(Sweep.created_at)
        .with_for_update(skip_locked=True)
        .limit(200)
        .all()
    )
    finished = []
    for sweep in sweeps:
        _advance(db, storage, sweep, now)
        if sweep.status in JOB_TERMINAL:
            finished.append(sweep.id)
    return finished


def cancel_sweep(db: Session, sweep: Sweep, now: datetime) -> None:
    if sweep.status in JOB_TERMINAL:
        return
    sweep.submitted = len(sweep.trials)  # nothing more starts
    for job in sweep.jobs:
        if job.status in ACTIVE:
            jobs.cancel_job(db, job, now)
    sweep.result = summary(sweep)
    _finish(sweep, JobStatus.CANCELLED, now)
