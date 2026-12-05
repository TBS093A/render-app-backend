"""Whether a succeeded task is checked, and the check task when it is."""

from __future__ import annotations

import random

from sqlalchemy.orm import Session

from xgpu.compute.models import Server
from xgpu.config import get_settings
from xgpu.events.outbox import emit, job_topic
from xgpu.jobs.domain import AttemptStatus, TaskStatus, Verification
from xgpu.jobs.models import Attempt, Task, TaskGroup
from xgpu.workloads.base import get_workload

_rng = random.Random()


def check_chance(server: Server, *, rate: float, probation: int) -> float:
    """1 during the node's probation (its first checks), then more often the worse its record."""
    if server.checks < probation:
        return 1.0
    return max(rate, 1.0 - server.reputation)


def _was_rejected(task: Task) -> bool:
    return any(attempt.status == AttemptStatus.REJECTED for attempt in task.attempt_list)


def plan_check(db: Session, task: Task, attempt: Attempt, rng: random.Random = _rng) -> Task | None:
    """Called when ``task`` succeeded through ``attempt``: sets its verification and returns the
    check task when one is due. Work on the job owner's own nodes is trusted."""
    if task.is_check:
        return None
    job = task.job
    server = attempt.server
    if server is None or server.user_id == job.user_id:
        task.verification = Verification.SKIPPED
        return None
    settings = get_settings()
    chance = 1.0 if _was_rejected(task) else check_chance(
        server, rate=settings.verify_rate, probation=settings.verify_probation
    )
    workload = get_workload(job.workload_type)
    spec = workload.check_spec(workload.parse(job.params), task.spec, rng) if rng.random() < chance else None
    if spec is None:
        task.verification = Verification.SKIPPED
        return None

    group = TaskGroup(index=max(g.index for g in job.groups) + 1, size=1, status=TaskStatus.PENDING)
    check = Task(index=max(t.index for t in job.tasks) + 1, rank=0, spec=spec, verifies=task, group=group)
    job.groups.append(group)
    job.tasks.append(check)
    db.flush()
    task.verification = Verification.PENDING
    emit(
        db,
        job_topic(job.id),
        "task.check_planned",
        task_id=task.id,
        server_id=server.id,
        # the new task as job details list it, so live views can add it without reloading
        check_task={"id": check.id, "index": check.index, "group_id": group.id, "rank": 0, "spec": spec},
    )
    return check
