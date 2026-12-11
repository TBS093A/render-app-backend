"""Sweep & Adaptive HPO lifecycle: grid/list sweeps AND persistent adaptive HPO (TPE/Random + ASHA).

- **Grid / explicit sweeps**: trials are expanded upfront; at most ``max_parallel`` run at once.
- **Adaptive HPO mode** (Review #6 / H01–H03): users declare a ``search_space`` (``ParamDim``),
  ``strategy`` (``tpe`` | ``random``), ``objective``, ``max_trials``, and optional ``pruner``
  (``AshaPruner``). Real worker ``Job``s are launched incrementally; completed worker metrics feed
  directly into ``AdaptiveSearcher`` to propose subsequent hyperparameters, intermediate metrics
  trigger ASHA pruning (``PRUNED`` distinct from ``FAILED``), and full state is persisted in
  ``Sweep.hpo_state`` so control-plane restarts resume cleanly without duplicating trials.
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
from xgpu.quotas import check_priority
from xgpu.storage.base import Storage
from xgpu.sweeps.hpo import (
    AdaptiveSearcher,
    AshaPruner,
    HpoStudyController,
    ParamDim,
    StudyBudget,
    TrialState,
)
from xgpu.sweeps.models import Sweep
from xgpu.workloads.base import WorkloadError, get_workload

MAX_TRIALS = 100
DURATION = "duration_seconds"
ACTIVE = (JobStatus.PENDING, JobStatus.RUNNING)


def expand(base: dict, grid: dict[str, list] | None, overrides: list[dict] | None) -> list[dict]:
    """Trials as [{"overrides", "params"}]: one per grid point, or one per explicit override."""
    if bool(grid) == bool(overrides):
        raise WorkloadError("Give either a grid or a list of trials (or a search_space)")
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


def _pruned_indices(sweep: Sweep) -> set[int]:
    if not sweep.hpo_state:
        return set()
    return {
        int(t["trial_id"]) - 1
        for t in sweep.hpo_state.get("trials", [])
        if t.get("state") == TrialState.PRUNED.value
    }


def _restore_controller(sweep: Sweep) -> HpoStudyController:
    assert sweep.hpo_state is not None
    ctrl = HpoStudyController.from_snapshot(sweep.hpo_state)
    pruner_cfg = (sweep.search_config or {}).get("pruner") or {}
    ctrl.pruner = AshaPruner(
        min_step=int(pruner_cfg.get("min_step", 1)),
        reduction_factor=int(pruner_cfg.get("reduction_factor", 2)),
        maximize=ctrl.searcher.maximize,
        min_trials_at_rung=int(pruner_cfg.get("min_trials_at_rung", 3)),
    )
    return ctrl


def summary(sweep: Sweep) -> dict:
    """Every trial with its job, status and metric; the best trial by the objective."""
    objective = sweep.objective
    start_errors = (sweep.result or {}).get("start_errors", {})
    pruned = _pruned_indices(sweep)
    rows = []
    for index, trial in enumerate(sweep.trials):
        job = sweep.job_of(index)
        row = {"trial": index, "overrides": trial["overrides"], "job_id": job.id if job else None}
        if index in pruned:
            row["status"] = TrialState.PRUNED.value
            if objective and sweep.hpo_state:
                t_rec = next((t for t in sweep.hpo_state.get("trials", []) if int(t["trial_id"]) == index + 1), None)
                if t_rec is not None:
                    row["metric"] = t_rec.get("objective")
        elif job is not None:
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
    out = {
        "trials": rows,
        "best": best,
        "succeeded": sum(row["status"] == JobStatus.SUCCEEDED.value for row in rows),
        "failed": sum(row["status"] == JobStatus.FAILED.value for row in rows),
        "start_errors": start_errors,
    }
    if sweep.search_config:
        out["pruned"] = sum(row["status"] == TrialState.PRUNED.value for row in rows)
        out["strategy"] = sweep.search_config.get("strategy", "tpe")
        out["stop_reason"] = (sweep.hpo_state or {}).get("stop_reason")
    return out


def find_submitted(db: Session, user: User, idempotency_key: str) -> Sweep | None:
    return db.query(Sweep).filter(Sweep.user_id == user.id, Sweep.idempotency_key == idempotency_key).first()


def _validate_search_space(raw_space: list[dict]) -> list[ParamDim]:
    if not raw_space:
        raise WorkloadError("search_space must contain at least one parameter dimension")
    dims: list[ParamDim] = []
    seen: set[str] = set()
    for entry in raw_space:
        dim = ParamDim.from_dict(entry)
        if dim.name in seen:
            raise WorkloadError(f"Duplicate search_space parameter {dim.name!r}")
        seen.add(dim.name)
        if dim.kind not in ("float", "log_float", "int", "categorical"):
            raise WorkloadError(f"Unsupported search_space kind {dim.kind!r} for {dim.name!r}")
        if dim.kind == "categorical":
            if not dim.choices:
                raise WorkloadError(f"Categorical dimension {dim.name!r} requires non-empty choices")
        else:
            if dim.low is None or dim.high is None or dim.low > dim.high:
                raise WorkloadError(f"Numeric dimension {dim.name!r} requires low <= high")
            if dim.kind == "log_float" and dim.low <= 0:
                raise WorkloadError(f"log_float dimension {dim.name!r} requires low > 0")
        dims.append(dim)
    return dims


def create_sweep(
    db: Session,
    storage: Storage,
    user: User,
    workload_type: str,
    params: dict,
    *,
    grid: dict[str, list] | None = None,
    trials: list[dict] | None = None,
    search_space: list[dict] | None = None,
    strategy: str = "tpe",
    max_trials: int | None = None,
    seed: int = 42,
    n_startup_trials: int = 2,
    pruner: dict | None = None,
    objective: dict | None = None,
    max_parallel: int = 4,
    name: str | None = None,
    priority: int = 0,
    idempotency_key: str | None = None,
    project_id: int | None = None,
) -> Sweep:
    workload = get_workload(workload_type)
    check_objective(objective)
    check_priority(user, priority)

    if search_space is not None:
        if grid or trials:
            raise WorkloadError("Give either search_space (adaptive HPO), grid, or explicit trials")
        if objective is None:
            raise WorkloadError("Adaptive HPO (search_space) requires an objective {metric, goal}")
        dims = _validate_search_space(search_space)
        total_budget = max_trials if max_trials is not None else 10
        if not 1 <= total_budget <= MAX_TRIALS:
            raise WorkloadError(f"max_trials must be between 1 and {MAX_TRIALS}")
        try:
            searcher = AdaptiveSearcher(
                space=dims,
                algorithm=strategy,
                maximize=objective["goal"] == "max",
                seed=seed,
                n_startup_trials=n_startup_trials,
            )
        except ValueError as exc:
            raise WorkloadError(str(exc), status_code=422) from exc

        # Dry-run validate one sampled point upfront so bad base params fail immediately
        sample_point = searcher.suggest([])
        workload.validate(db, user, {**params, **sample_point})
        # Reset searcher deterministically before real study starts
        searcher = AdaptiveSearcher(
            space=dims,
            algorithm=strategy,
            maximize=objective["goal"] == "max",
            seed=seed,
            n_startup_trials=n_startup_trials,
        )
        now = datetime.utcnow()
        search_config = {
            "strategy": strategy,
            "base_params": dict(params),
            "max_trials": total_budget,
            "seed": seed,
            "n_startup_trials": n_startup_trials,
            "space": [d.to_dict() for d in dims],
            "pruner": dict(pruner or {}),
        }
        sweep = Sweep(
            user_id=user.id,
            project_id=project_id,
            name=name,
            workload_type=workload.name,
            trials=[],
            search_config=search_config,
            objective=objective,
            max_parallel=max_parallel,
            submitted=0,
            priority=priority,
            status=JobStatus.PENDING,
            idempotency_key=idempotency_key,
        )
        db.add(sweep)
        db.flush()
        ctrl = HpoStudyController(
            study_id=sweep.id,
            searcher=searcher,
            budget=StudyBudget(max_trials=total_budget),
            started_at=now,
        )
        sweep.hpo_state = ctrl.snapshot()
        _fill_hpo(db, storage, sweep, now)
        sweep.result = summary(sweep)
        return sweep

    expanded = expand(params, grid, trials)
    for index, trial in enumerate(expanded):
        try:
            workload.validate(db, user, trial["params"])
        except WorkloadError as exc:
            raise WorkloadError(f"trial {index + 1} {trial['overrides']}: {exc}", exc.status_code) from exc
    sweep = Sweep(
        user_id=user.id,
        project_id=project_id,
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
                project_id=sweep.project_id,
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


def _sync_hpo_from_jobs(sweep: Sweep, ctrl: HpoStudyController) -> None:
    """Sync live worker Job outcomes & metrics into the persistent HPO controller."""
    assert sweep.objective is not None
    metric_name = sweep.objective["metric"]
    for t_rec in ctrl.trials:
        idx = t_rec.trial_id - 1
        if t_rec.state != TrialState.RUNNING:
            continue
        job = sweep.job_of(idx)
        if job is None:
            continue
        if job.status == JobStatus.SUCCEEDED:
            val = metric(job, metric_name)
            if val is not None:
                ctrl.complete_trial(t_rec.trial_id, objective=val)
            else:
                ctrl.fail_trial(t_rec.trial_id)
        elif job.status in (JobStatus.FAILED, JobStatus.CANCELLED):
            ctrl.fail_trial(t_rec.trial_id)


def _fill_hpo(db: Session, storage: Storage, sweep: Sweep, now: datetime) -> HpoStudyController:
    """Ask the persistent adaptive searcher for next trials up to max_parallel & launch real Jobs."""
    ctrl = _restore_controller(sweep)
    _sync_hpo_from_jobs(sweep, ctrl)

    base_params = dict((sweep.search_config or {}).get("base_params") or {})
    trials_list = list(sweep.trials or [])
    active = sum(job.status in ACTIVE for job in sweep.jobs)

    while active < sweep.max_parallel:
        proposed = ctrl.next_trial(now=now)
        if proposed is None:
            break
        idx = proposed.trial_id - 1
        entry = {"overrides": dict(proposed.params), "params": {**base_params, **proposed.params}}
        trials_list.append(entry)
        sweep.trials = list(trials_list)
        _submit_trial(db, storage, sweep, idx)
        sweep.submitted = len(trials_list)
        if sweep.job_of(idx) is not None:
            active += 1
        else:
            ctrl.fail_trial(proposed.trial_id)

    sweep.hpo_state = ctrl.snapshot()
    return ctrl


def report_trial_metric(
    db: Session,
    sweep: Sweep,
    trial_index: int,
    *,
    step: int,
    value: float,
    now: datetime,
) -> dict[str, Any]:
    """Record an intermediate metric from a worker trial and apply ASHA pruning (H02)."""
    if not sweep.search_config or not sweep.hpo_state:
        raise WorkloadError("Intermediate metric pruning requires an adaptive HPO sweep", status_code=422)
    if not 0 <= trial_index < len(sweep.trials):
        raise WorkloadError(f"Trial {trial_index} not found", status_code=404)
    ctrl = _restore_controller(sweep)
    _sync_hpo_from_jobs(sweep, ctrl)
    state = ctrl.report_intermediate(trial_index + 1, step=step, value=value)
    if state == TrialState.PRUNED:
        job = sweep.job_of(trial_index)
        if job is not None and job.status in ACTIVE:
            jobs.cancel_job(db, job, now)
    sweep.hpo_state = ctrl.snapshot()
    sweep.result = summary(sweep)
    return {"trial": trial_index, "step": step, "value": value, "state": state.value, "pruned": state == TrialState.PRUNED}


def _finish(sweep: Sweep, status: JobStatus, now: datetime, error: str | None = None) -> None:
    transition(sweep, status)
    sweep.finished_at = now
    sweep.error = error


def _advance(db: Session, storage: Storage, sweep: Sweep, now: datetime) -> None:
    if sweep.search_config and sweep.hpo_state:
        ctrl = _fill_hpo(db, storage, sweep, now)
        if any(job.status == JobStatus.RUNNING for job in sweep.jobs):
            transition(sweep, JobStatus.RUNNING)
        budget_done = ctrl._check_budget(now) is not None
        sweep.hpo_state = ctrl.snapshot()
        sweep.result = summary(sweep)
        if not (budget_done and all(job.status in JOB_TERMINAL for job in sweep.jobs)):
            return
        if sweep.result["succeeded"]:
            _finish(sweep, JobStatus.SUCCEEDED, now)
        else:
            _finish(sweep, JobStatus.FAILED, now, "every trial failed")
        return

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
    """Reconciler step: submit waiting/adaptive trials and finish sweeps whose trials all ended."""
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
    if sweep.hpo_state:
        state = dict(sweep.hpo_state)
        state["stop_reason"] = "cancelled"
        sweep.hpo_state = state
    for job in sweep.jobs:
        if job.status in ACTIVE:
            jobs.cancel_job(db, job, now)
    sweep.result = summary(sweep)
    _finish(sweep, JobStatus.CANCELLED, now)
