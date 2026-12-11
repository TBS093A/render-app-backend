"""Job lifecycle operations shared by the user API, the agent API and the scheduler.

Functions here change state through the state machine (xgpu.jobs.domain.transition) and record
events in the outbox; callers own the transaction (commit / rollback).

Lock order: the job row first, then its groups / tasks / attempts. Any change to an attempt can
touch the whole job (aggregate status, cancelling a failed job's other attempts), so two requests
about two attempts of one job would otherwise deadlock. Callers that wait for locks take the job
with ``lock_attempt``; the scheduler locks job and rows together with SKIP LOCKED (never waits).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from xgpu.events.outbox import emit, job_topic
from xgpu.identity.models import User
from xgpu.jobs.domain import (
    ATTEMPT_ACTIVE,
    JOB_TERMINAL,
    TASK_TERMINAL,
    AttemptStatus,
    JobStatus,
    TaskStatus,
    Verification,
    transition,
)
from xgpu.jobs.models import Attempt, DeviceLease, Job, Task, TaskGroup
from xgpu.quotas import check_priority
from xgpu.storage.base import Storage
from xgpu.verification.sampling import plan_check
from xgpu.workloads.base import WorkloadError, get_workload

LOG_TAIL_LINES = 200


def lock_attempt(db: Session, attempt_id: int) -> Attempt | None:
    """The attempt, locked for update together with its job (job first, see the lock order)."""
    job_id = (
        db.query(Task.job_id).join(Attempt, Attempt.task_id == Task.id).filter(Attempt.id == attempt_id).scalar()
    )
    if job_id is None:
        return None
    db.query(Job.id).filter(Job.id == job_id).with_for_update().scalar()
    return db.query(Attempt).filter(Attempt.id == attempt_id).with_for_update().first()


def attempt_log_key(job: Job, attempt_id: int) -> str:
    """Storage key of an attempt's full log; the agent uploads it when the attempt ends (only its
    tail is kept in the database, see report_progress)."""
    return f"{job.user_id}/logs/{job.id}/{attempt_id}.log"


def find_submitted(db: Session, user: User, idempotency_key: str) -> Job | None:
    return db.query(Job).filter(Job.user_id == user.id, Job.idempotency_key == idempotency_key).first()


def submit_job(
    db: Session,
    storage: Storage,
    user: User,
    workload_type: str,
    raw_params: dict,
    priority: int = 0,
    idempotency_key: str | None = None,
    *,
    placement: dict | None = None,
    project_id: int | None = None,
    secret_refs: list[str] | None = None,
    actor=None,
    pipeline_id: str | None = None,
    pipeline_step: int | None = None,
    sweep_id: str | None = None,
    sweep_trial: int | None = None,
    endpoint_id: str | None = None,
    revision_id: str | None = None,
    traceparent: str | None = None,
) -> Job:
    from decimal import Decimal

    from xgpu.billing.budgets import estimate_job_cost, reserve_budget
    from xgpu.catalog.models import Dataset
    from xgpu.scheduling.selectors import PlacementConstraints
    from xgpu.secrets.models import SecretRef
    from xgpu.telemetry.tracing import get_trace_context
    from xgpu.tenancy.models import Project

    workload = get_workload(workload_type)
    if workload.internal and endpoint_id is None:
        raise WorkloadError(f"{workload_type} is started by the platform, not submitted as a job")
    if project_id is not None:
        proj = db.get(Project, project_id)
        if proj is not None and proj.max_priority is not None and priority > proj.max_priority:
            raise WorkloadError(
                f"Priority {priority} exceeds project limit ({proj.max_priority})", status_code=403
            )
    check_priority(user, priority)
    normalized_secrets = list(dict.fromkeys(str(s).strip() for s in (secret_refs or []) if str(s).strip()))
    if normalized_secrets:
        if project_id is None:
            raise WorkloadError("secret_refs require a project_id", status_code=422)
        existing = {
            row[0]
            for row in db.query(SecretRef.name)
            .filter(
                SecretRef.project_id == project_id,
                SecretRef.name.in_(normalized_secrets),
                SecretRef.revoked_at.is_(None),
            )
            .all()
        }
        missing = [name for name in normalized_secrets if name not in existing]
        if missing:
            raise WorkloadError(f"Unknown or revoked project secrets: {', '.join(missing)}", status_code=404)
    try:
        parsed_placement = PlacementConstraints.from_dict(placement)
    except ValueError as exc:
        raise WorkloadError(f"Invalid placement constraints: {exc}") from exc
    params = workload.validate(db, actor if actor is not None else user, raw_params or {})
    try:
        req = workload.requirements(params)
    except ValueError as exc:
        raise WorkloadError(f"Invalid resource requirements: {exc}") from exc
    resolved = workload.resolve(db, params, storage)
    groups = workload.plan(params, resolved)
    stored = {**params.model_dump(mode="json"), **resolved}

    # Pin all referenced datasets & active versions so active-job delete protection covers every workload.
    raw_ds_ids = sorted(
        {
            int(v)
            for k, v in stored.items()
            if (k == "dataset_id" or k.endswith("_dataset_id")) and isinstance(v, int) and not isinstance(v, bool)
        }
    )
    pinned_datasets: list[dict] = []
    if raw_ds_ids:
        ds_rows = {d.id: d for d in db.query(Dataset).filter(Dataset.id.in_(raw_ds_ids)).all()}
        for ds_id in raw_ds_ids:
            ds_row = ds_rows.get(ds_id)
            pinned_datasets.append(
                {
                    "dataset_id": ds_id,
                    "version": ds_row.active_version if ds_row is not None else None,
                }
            )

    # Atomically reserve estimated project budget (row-locked SELECT FOR UPDATE -> HTTP 402 if hard limit exceeded).
    budget_reserved = Decimal("0.0000")
    if project_id is not None:
        total_tasks = max(1, sum(len(g.tasks) for g in groups))
        gpu_units = (req.gpu_count if req.gpu else 0) * total_tasks
        cpu_units = float(req.cpu_cores or 1.0) * total_tasks
        estimate = estimate_job_cost(db, gpu_count=gpu_units, cpu_cores=cpu_units, estimated_hours=1.0)
        reserved_budget = reserve_budget(db, project_id=project_id, amount=estimate.expected_cost)
        if reserved_budget is not None:
            budget_reserved = estimate.expected_cost

    if traceparent is None:
        ctx = get_trace_context()
        traceparent = ctx.traceparent if ctx is not None else None
    job = Job(
        user_id=user.id,
        project_id=project_id,
        workload_type=workload.name,
        params=stored,
        priority=priority,
        status=JobStatus.PENDING,
        idempotency_key=idempotency_key,
        placement=parsed_placement.to_dict() if not parsed_placement.is_empty else None,
        secret_refs=normalized_secrets or None,
        pipeline_id=pipeline_id,
        pipeline_step=pipeline_step,
        sweep_id=sweep_id,
        sweep_trial=sweep_trial,
        endpoint_id=endpoint_id,
        revision_id=revision_id,
        traceparent=traceparent,
        budget_reserved_amount=budget_reserved,
        dataset_refs=pinned_datasets or None,
    )
    db.add(job)
    db.flush()
    index = 0
    for group_index, group_spec in enumerate(groups):
        group = TaskGroup(job_id=job.id, index=group_index, size=len(group_spec.tasks), status=TaskStatus.PENDING)
        db.add(group)
        db.flush()
        for rank, task_spec in enumerate(group_spec.tasks):
            db.add(Task(job_id=job.id, group_id=group.id, index=index, rank=rank, spec=task_spec.spec, max_attempts=task_spec.max_attempts))
            index += 1
    emit(db, job_topic(job.id), "job.created", job_id=job.id, tasks=index)
    return job


def _job_secret_values(db: Session, job: Job) -> tuple[str, ...]:
    """Resolve current values of ``job.secret_refs`` purely to mask accidental log/error leaks (G04)."""
    if not job.secret_refs or job.project_id is None:
        return ()
    from xgpu.secrets.store import build_secret_store

    store = build_secret_store()
    values: list[str] = []
    for name in job.secret_refs:
        resolved = store.resolve_latest(db, project_id=job.project_id, name=name)
        if resolved is not None:
            values.append(resolved.value)
    return tuple(values)


def release_attempt_leases(db: Session, attempt_id: int, now: datetime) -> int:
    """Release ONLY this attempt's active device leases (fenced by attempt_id, R02)."""
    return int(
        db.query(DeviceLease)
        .filter(DeviceLease.attempt_id == attempt_id, DeviceLease.active.is_(True))
        .update({"active": False, "released_at": now}, synchronize_session=False)
    )


def _finish_attempt(
    db: Session, attempt: Attempt, status: AttemptStatus, now: datetime, error: str | None = None
) -> bool:
    changed = transition(attempt, status)
    if changed:
        attempt.finished_at = now
        if error:
            attempt.error = error
        release_attempt_leases(db, attempt.id, now)
    return changed


def _cancel_active_attempts(
    db: Session, tasks: list[Task], now: datetime, exclude_id: int | None = None
) -> list[Task]:
    """Cancel the running attempts of the tasks; returns the tasks that had one."""
    stopped = []
    for task in tasks:
        for attempt in task.attempt_list:
            if attempt.id != exclude_id and attempt.status in ATTEMPT_ACTIVE:
                # The agent learns about it from the next heartbeat (attempt no longer active -> stop).
                _finish_attempt(db, attempt, AttemptStatus.CANCELLED, now)
                stopped.append(task)
    return stopped


def start_attempt(db: Session, attempt: Attempt, now: datetime, lease_seconds: int) -> None:
    from datetime import timedelta

    if transition(attempt, AttemptStatus.RUNNING):
        attempt.started_at = now
    attempt.lease_expires_at = now + timedelta(seconds=lease_seconds)
    task = attempt.task
    transition(task, TaskStatus.RUNNING)
    group = task.group
    if group.status == TaskStatus.ASSIGNED:
        transition(group, TaskStatus.RUNNING)
    emit(db, job_topic(task.job_id), "task.running", task_id=task.id, attempt_id=attempt.id, server_id=attempt.server_id)


def report_progress(db: Session, attempt: Attempt, progress: float | None, log_lines: list[str] | None) -> None:
    from xgpu.secrets.masking import mask_text

    task = attempt.task
    if progress is not None:
        progress = max(0.0, min(1.0, float(progress)))
        attempt.progress = progress
        task.progress = progress
    masked_lines: list[str] | None = None
    if log_lines:
        secrets = _job_secret_values(db, task.job)
        masked_lines = [mask_text(str(line), secrets) or "" for line in log_lines] if secrets else [str(line) for line in log_lines]
        lines = (attempt.log_tail.splitlines() if attempt.log_tail else []) + masked_lines
        attempt.log_tail = "\n".join(lines[-LOG_TAIL_LINES:])
    if progress is not None or masked_lines:
        emit(
            db,
            job_topic(task.job_id),
            "task.progress",
            task_id=task.id,
            attempt_id=attempt.id,
            progress=task.progress,
            log_lines=list(masked_lines or [])[-50:],
        )


def complete_attempt(db: Session, storage: Storage, attempt: Attempt, now: datetime) -> None:
    _finish_attempt(db, attempt, AttemptStatus.SUCCEEDED, now)
    attempt.progress = 1.0
    task = attempt.task
    transition(task, TaskStatus.SUCCEEDED)
    task.progress = 1.0
    group = task.group
    if all(t.status == TaskStatus.SUCCEEDED for t in group.tasks):
        transition(group, TaskStatus.SUCCEEDED)
    emit(db, job_topic(task.job_id), "task.succeeded", task_id=task.id, attempt_id=attempt.id)
    plan_check(db, task, attempt)
    aggregate_job(db, storage, task.job, now)


def _release_job_budget(db: Session, job: Job) -> None:
    """Release any unspent project budget reservation when a job reaches a terminal state."""
    from decimal import Decimal
    from xgpu.billing.budgets import release_budget_reservation

    reserved = Decimal(str(job.budget_reserved_amount or 0))
    if job.project_id is not None and reserved > 0:
        release_budget_reservation(db, project_id=job.project_id, amount=reserved)
        job.budget_reserved_amount = Decimal("0")


def fail_attempt(
    db: Session,
    storage: Storage,
    attempt: Attempt,
    now: datetime,
    error: str | None,
    status: AttemptStatus = AttemptStatus.FAILED,
) -> None:
    """The attempt failed or was lost: classify failure, apply typed retry/backoff/OOM policy, or fail."""
    from xgpu.compute.models import Server, ServerStatus
    from xgpu.config import get_settings
    from xgpu.jobs.retry_policy import RetryPolicy, classify_failure, evaluate_retry
    from xgpu.secrets.masking import mask_text

    task = attempt.task
    group = task.group
    job = task.job
    if error:
        secrets = _job_secret_values(db, job)
        if secrets:
            error = mask_text(error, secrets)
    if not _finish_attempt(db, attempt, status, now, error):
        return
    reason = classify_failure(error, status.value)
    emit(
        db,
        job_topic(job.id),
        f"attempt.{status.value.lower()}",
        task_id=task.id,
        attempt_id=attempt.id,
        error=error,
        failure_reason=reason.value,
    )
    if task.status in TASK_TERMINAL:
        return

    prior_reason_failures = sum(
        1
        for prior in task.attempt_list
        if prior.id != attempt.id
        and prior.status in (AttemptStatus.FAILED, AttemptStatus.LOST)
        and classify_failure(prior.error, prior.status.value) == reason
    )
    base_policy = RetryPolicy.default()
    policy = RetryPolicy(
        max_retries_by_reason=base_policy.max_retries_by_reason,
        base_backoff_seconds=float(get_settings().retry_backoff_base_seconds),
        max_backoff_seconds=base_policy.max_backoff_seconds,
        oom_vram_fallback_multiplier=base_policy.oom_vram_fallback_multiplier,
    )
    current_vram_mb = group.min_gpu_memory_mb_override
    if current_vram_mb is None and attempt.server_id is not None:
        server = db.get(Server, attempt.server_id)
        if server is not None and server.gpu_memory_mb:
            current_vram_mb = int(server.gpu_memory_mb)

    decision = evaluate_retry(
        reason=reason,
        prior_reason_failures=prior_reason_failures,
        policy=policy,
        current_vram_mb=current_vram_mb,
        seed_key=f"{job.id}:{task.id}",
    )

    if not decision.should_retry or task.attempts >= task.max_attempts:
        task.error = error or f"attempt {status.value.lower()}"
        transition(task, TaskStatus.FAILED)
        transition(group, TaskStatus.FAILED)
        emit(
            db,
            job_topic(job.id),
            "task.failed",
            task_id=task.id,
            error=task.error,
            failure_reason=reason.value,
            retry_explanation=decision.explanation,
        )
        aggregate_job(db, storage, job, now)
        return

    if decision.backoff_seconds > 0:
        group.retry_after_at = now + timedelta(seconds=decision.backoff_seconds)
    else:
        group.retry_after_at = None

    if decision.fallback_min_vram_mb is not None:
        has_larger = (
            db.query(Server.id)
            .filter(
                Server.status == ServerStatus.ONLINE,
                Server.gpu_memory_mb >= decision.fallback_min_vram_mb,
            )
            .first()
            is not None
        )
        if has_larger:
            group.min_gpu_memory_mb_override = max(
                int(group.min_gpu_memory_mb_override or 0),
                int(decision.fallback_min_vram_mb),
            )

    _requeue(db, task, attempt, now)


def preempt_attempt(
    db: Session,
    attempt: Attempt,
    now: datetime,
    reason: str,
    *,
    checkpoint_saved: bool | None = None,
) -> None:
    """Stop the attempt to make room for other work. The task goes back to the queue and the try
    is not counted; work that keeps checkpoints resumes from them (xgpu.workloads.inputs)."""
    if not _finish_attempt(db, attempt, AttemptStatus.PREEMPTED, now, reason):
        return
    task = attempt.task
    payload: dict = {"task_id": task.id, "attempt_id": attempt.id, "error": reason}
    if checkpoint_saved is not None:
        payload["checkpoint_saved"] = checkpoint_saved
    emit(db, job_topic(task.job_id), "attempt.preempted", **payload)
    if task.status in TASK_TERMINAL:
        return
    for member in [task, *_requeue(db, task, attempt, now)]:
        member.attempts = max(0, member.attempts - 1)


def request_graceful_preemption(
    db: Session,
    attempt: Attempt,
    now: datetime,
    reason: str,
    *,
    grace_seconds: int,
) -> str:
    """Request a graceful checkpoint save before preemption/drain (T04).

    - If the attempt has not started yet (``ASSIGNED``) or ``grace_seconds <= 0``, preempts
      immediately and returns ``"preempted"``.
    - If ``RUNNING``, transitions the attempt (and all ``RUNNING`` gang peers in the same
      ``TaskGroup``) to ``CHECKPOINT_REQUESTED`` with ``checkpoint_deadline_at = now + grace``
      while KEEPING all ``DeviceLease`` rows active/fenced until confirmation or deadline expiry.
      Returns ``"checkpoint_requested"``.
    - Returns ``"already_requested"`` if already in ``CHECKPOINT_REQUESTED``, or ``"noop"`` if inactive.
    """
    from datetime import timedelta

    if attempt.status == AttemptStatus.CHECKPOINT_REQUESTED:
        return "already_requested"
    if attempt.status not in ATTEMPT_ACTIVE:
        return "noop"
    if grace_seconds <= 0 or attempt.status == AttemptStatus.ASSIGNED:
        preempt_attempt(db, attempt, now, reason)
        return "preempted"

    deadline = now + timedelta(seconds=grace_seconds)
    group = attempt.task.group
    targets = [attempt]
    if group.size > 1:
        targets = [
            a
            for t in group.tasks
            for a in t.attempt_list
            if a.status in (AttemptStatus.RUNNING, AttemptStatus.ASSIGNED)
        ]

    for target in targets:
        if target.status == AttemptStatus.CHECKPOINT_REQUESTED:
            continue
        transition(target, AttemptStatus.CHECKPOINT_REQUESTED)
        target.checkpoint_requested_at = now
        target.checkpoint_deadline_at = deadline
        target.checkpoint_reason = reason
        # Ensure lease stays valid through the checkpoint window while the agent flushes state.
        if target.lease_expires_at is None or target.lease_expires_at < deadline:
            target.lease_expires_at = deadline
        emit(
            db,
            job_topic(target.task.job_id),
            "attempt.checkpoint_requested",
            task_id=target.task_id,
            attempt_id=target.id,
            reason=reason,
            grace_seconds=grace_seconds,
            deadline_at=deadline.isoformat(),
        )
    return "checkpoint_requested"


def complete_checkpoint_preemption(
    db: Session,
    attempt: Attempt,
    now: datetime,
    *,
    hard_stop: bool = False,
) -> bool:
    """Finalize a ``CHECKPOINT_REQUESTED`` attempt once checkpoint is saved or deadline expires (T04).

    Releases fenced ``DeviceLease`` rows and requeues the task/gang without consuming a retry.
    """
    if attempt.status not in (AttemptStatus.CHECKPOINT_REQUESTED, AttemptStatus.RUNNING):
        return False
    base_reason = attempt.checkpoint_reason or "preempted"
    reason = f"{base_reason} (checkpoint deadline expired — hard stop)" if hard_stop else f"{base_reason} (checkpoint saved)"
    preempt_attempt(db, attempt, now, reason, checkpoint_saved=not hard_stop)
    return True


def _requeue(db: Session, task: Task, attempt: Attempt, now: datetime) -> list[Task]:
    """Put the task back to PENDING. A gang restarts as a whole: the other members are stopped and
    re-queued together. Returns the other members whose running attempt was stopped."""
    group = task.group
    stopped: list[Task] = []
    if group.size > 1:
        stopped = _cancel_active_attempts(db, group.tasks, now, exclude_id=attempt.id)
        for member in group.tasks:
            if member.status not in TASK_TERMINAL:
                transition(member, TaskStatus.PENDING)
                member.progress = 0.0
        if group.status not in TASK_TERMINAL:
            transition(group, TaskStatus.PENDING)
        group.site = None
    else:
        transition(task, TaskStatus.PENDING)
        task.progress = 0.0
        transition(group, TaskStatus.PENDING)
    emit(db, job_topic(task.job_id), "task.requeued", task_id=task.id, attempts=task.attempts)
    return stopped


def cancel_job(db: Session, job: Job, now: datetime) -> None:
    if job.status in JOB_TERMINAL:
        return
    job.cancel_requested = True
    _cancel_active_attempts(db, job.tasks, now)
    for task in job.tasks:
        if task.status not in TASK_TERMINAL:
            transition(task, TaskStatus.CANCELLED)
    for group in job.groups:
        if group.status not in TASK_TERMINAL:
            transition(group, TaskStatus.CANCELLED)
    transition(job, JobStatus.CANCELLED)
    job.finished_at = now
    _release_job_budget(db, job)
    emit(db, job_topic(job.id), "job.cancelled", job_id=job.id)


def aggregate_job(db: Session, storage: Storage, job: Job, now: datetime) -> None:
    """Derive the job status from its work tasks. Check tasks (result verification) never decide
    it; a job waits until every checked task has its verdict."""
    if job.status in JOB_TERMINAL:
        return
    work = [task for task in job.tasks if not task.is_check]
    statuses = [task.status for task in work]
    if any(status == TaskStatus.FAILED for status in statuses):
        failed = next(task for task in work if task.status == TaskStatus.FAILED)
        _cancel_active_attempts(db, job.tasks, now)
        for task in job.tasks:
            if task.status not in TASK_TERMINAL:
                transition(task, TaskStatus.CANCELLED)
        for group in job.groups:
            if group.status not in TASK_TERMINAL:
                transition(group, TaskStatus.CANCELLED)
        job.error = f"task {failed.index} failed: {failed.error}"
        transition(job, JobStatus.FAILED)
        job.finished_at = now
        _release_job_budget(db, job)
        emit(db, job_topic(job.id), "job.failed", job_id=job.id, error=job.error)
        return
    awaiting_verdict = any(task.verification == Verification.PENDING for task in work)
    if statuses and all(status == TaskStatus.SUCCEEDED for status in statuses) and not awaiting_verdict:
        workload = get_workload(job.workload_type)
        prefix = workload.output_prefix(job)
        if prefix:
            from xgpu.workloads.outputs import publish_accepted_outputs

            publish_accepted_outputs(storage, job, prefix)
        job.result = workload.finalize(db, storage, job)
        transition(job, JobStatus.SUCCEEDED)
        job.finished_at = now
        _release_job_budget(db, job)
        emit(db, job_topic(job.id), "job.succeeded", job_id=job.id, result=job.result)
        return
    if job.status == JobStatus.PENDING and any(status != TaskStatus.PENDING for status in statuses):
        transition(job, JobStatus.RUNNING)
        job.started_at = job.started_at or now
        emit(db, job_topic(job.id), "job.running", job_id=job.id)
