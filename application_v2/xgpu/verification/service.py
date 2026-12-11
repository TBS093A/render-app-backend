"""Verdicts on checked tasks (a reconciler step) and what follows from them."""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy.orm import Session

from xgpu.events.outbox import emit, job_topic
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import TASK_TERMINAL, AttemptStatus, TaskStatus, Verification, transition
from xgpu.jobs.models import Attempt, Job, Task
from xgpu.storage.base import Storage
from xgpu.workloads.base import check_prefix, get_workload

logger = logging.getLogger(__name__)


def succeeded_attempt(task: Task) -> Attempt | None:
    return next((a for a in reversed(task.attempt_list) if a.status == AttemptStatus.SUCCEEDED), None)


def latest_check(db: Session, task: Task) -> Task | None:
    return db.query(Task).filter(Task.verifies_task_id == task.id).order_by(Task.id.desc()).first()


def reject(db: Session, task: Task, attempt: Attempt, reason: str, now: datetime) -> None:
    """The output of ``attempt`` was wrong: run the task again (on another node) or fail it."""
    transition(attempt, AttemptStatus.REJECTED)
    attempt.error = reason
    task.error = reason
    task.verification = Verification.FAILED
    group = task.group
    if task.attempts >= task.max_attempts:
        transition(task, TaskStatus.FAILED)
        transition(group, TaskStatus.FAILED)
    else:
        transition(task, TaskStatus.PENDING)
        task.progress = 0.0
        transition(group, TaskStatus.PENDING)
        group.site = None
    emit(
        db,
        job_topic(task.job_id),
        "task.rejected",
        task_id=task.id,
        attempt_id=attempt.id,
        status=task.status.value,  # PENDING (runs again elsewhere) or FAILED (no attempts left)
        error=reason,
    )


def inconclusive(db: Session, task: Task, reason: str) -> None:
    """No verdict (the check did not run through, or its output is unusable): nobody is blamed."""
    task.verification = Verification.INCONCLUSIVE
    emit(db, job_topic(task.job_id), "task.check_inconclusive", task_id=task.id, reason=reason)


def _verdict(db: Session, storage: Storage, task: Task, check: Task, now: datetime) -> None:
    job = task.job
    original = succeeded_attempt(task)
    checker = succeeded_attempt(check)
    if check.status != TaskStatus.SUCCEEDED or original is None or checker is None:
        inconclusive(db, task, f"check task ended {check.status.value}")
        return
    try:
        difference = get_workload(job.workload_type).compare(storage, job, task, check)
    except Exception as exc:  # missing or unreadable output: no fault can be attributed
        logger.warning("Check of task %s inconclusive: %s", task.id, exc)
        inconclusive(db, task, f"outputs could not be compared: {exc}")
        return
    if difference is None:
        task.verification = Verification.PASSED
        for server in {original.server, checker.server} - {None}:
            server.checks_passed += 1
        emit(db, job_topic(job.id), "task.verified", task_id=task.id, check_task_id=check.id)
        return
    if original.server is not None:
        original.server.checks_failed += 1
    reject(db, task, original, f"result rejected by a check on another node: {difference}", now)


def judge_checks(db: Session, storage: Storage, now: datetime) -> int:
    """Reconciler step: decide every checked task whose check task has finished or passed deadline."""
    from datetime import timedelta

    from xgpu.config import get_settings

    deadline = timedelta(seconds=max(1, get_settings().verify_deadline_seconds))
    pending = (
        db.query(Task)
        .join(Job, Job.id == Task.job_id)
        .filter(Task.verification == Verification.PENDING)
        .order_by(Task.id)
        .with_for_update(of=[Task, Job], skip_locked=True)  # job too: see jobs.service lock order
        .limit(200)
        .all()
    )
    decided = 0
    for task in pending:
        check = latest_check(db, task)
        if check is not None and check.status not in TASK_TERMINAL:
            original = succeeded_attempt(task)
            reference_time = (original.finished_at if original and original.finished_at else task.job.created_at)
            if reference_time is None or (now - reference_time) < deadline:
                continue
            # Verification deadline exceeded (e.g. no second checker node available): cancel pending check
            # and resolve explicitly as INCONCLUSIVE so the job never hangs forever.
            jobs._cancel_active_attempts(db, [check], now)
            transition(check, TaskStatus.CANCELLED)
            if check.group is not None and check.group.status not in TASK_TERMINAL:
                transition(check.group, TaskStatus.CANCELLED)
            inconclusive(db, task, f"verification deadline exceeded ({int(deadline.total_seconds())}s, no checker available)")
            decided += 1
            jobs.aggregate_job(db, storage, task.job, now)
            continue
        if check is None:
            inconclusive(db, task, "the check task is gone")
        else:
            _verdict(db, storage, task, check, now)
            try:
                storage.delete_prefix(check_prefix(task.job, check))
            except Exception:
                logger.warning("Could not remove the output of check task %s", check.id, exc_info=True)
        decided += 1
        jobs.aggregate_job(db, storage, task.job, now)
    return decided
