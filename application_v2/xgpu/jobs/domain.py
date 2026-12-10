"""Job lifecycle: statuses and the allowed transitions between them (state machine pattern).

Every status change of a job, task group, task or attempt goes through :func:`transition`, so the
allowed lifecycle is defined in exactly one place.
"""

from __future__ import annotations

import enum


class JobStatus(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TaskStatus(str, enum.Enum):
    """Used for both tasks and task groups (a group moves as one unit for gang scheduling)."""

    PENDING = "PENDING"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AttemptStatus(str, enum.Enum):
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    CHECKPOINT_REQUESTED = "CHECKPOINT_REQUESTED"  # graceful preemption/drain: waiting for checkpoint save
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    LOST = "LOST"  # lease expired: the node stopped reporting
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"  # reported success, but a check of its output disagreed
    PREEMPTED = "PREEMPTED"  # stopped to make room for other work; the try is not counted


class Verification(str, enum.Enum):
    """Whether the output of a succeeded task was checked on another node (see xgpu.verification)."""

    SKIPPED = "SKIPPED"  # ran on the job owner's node, not sampled, or the workload has no check
    PENDING = "PENDING"  # a check task is on its way; the job waits for the verdict
    PASSED = "PASSED"
    FAILED = "FAILED"  # the attempt was rejected and the task re-run elsewhere
    INCONCLUSIVE = "INCONCLUSIVE"  # the check itself could not finish


JOB_TERMINAL = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})
TASK_TERMINAL = frozenset({TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED})
ATTEMPT_ACTIVE = frozenset({AttemptStatus.ASSIGNED, AttemptStatus.RUNNING, AttemptStatus.CHECKPOINT_REQUESTED})

JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.RUNNING, JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.FAILED: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

TASK_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING: frozenset({TaskStatus.ASSIGNED, TaskStatus.FAILED, TaskStatus.CANCELLED}),
    # back to PENDING when the attempt is lost / failed and a retry is allowed
    TaskStatus.ASSIGNED: frozenset(
        {TaskStatus.RUNNING, TaskStatus.SUCCEEDED, TaskStatus.PENDING, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
    TaskStatus.RUNNING: frozenset({TaskStatus.SUCCEEDED, TaskStatus.PENDING, TaskStatus.FAILED, TaskStatus.CANCELLED}),
    # a check rejected the result: run again elsewhere, or fail when no attempts are left
    TaskStatus.SUCCEEDED: frozenset({TaskStatus.PENDING, TaskStatus.FAILED}),
    TaskStatus.FAILED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}

ATTEMPT_TRANSITIONS: dict[AttemptStatus, frozenset[AttemptStatus]] = {
    AttemptStatus.ASSIGNED: frozenset(
        {
            AttemptStatus.RUNNING,
            AttemptStatus.CHECKPOINT_REQUESTED,
            AttemptStatus.SUCCEEDED,
            AttemptStatus.FAILED,
            AttemptStatus.LOST,
            AttemptStatus.CANCELLED,
            AttemptStatus.PREEMPTED,
        }
    ),
    AttemptStatus.RUNNING: frozenset(
        {
            AttemptStatus.CHECKPOINT_REQUESTED,
            AttemptStatus.SUCCEEDED,
            AttemptStatus.FAILED,
            AttemptStatus.LOST,
            AttemptStatus.CANCELLED,
            AttemptStatus.PREEMPTED,
        }
    ),
    AttemptStatus.CHECKPOINT_REQUESTED: frozenset(
        {
            AttemptStatus.SUCCEEDED,
            AttemptStatus.FAILED,
            AttemptStatus.LOST,
            AttemptStatus.CANCELLED,
            AttemptStatus.PREEMPTED,
        }
    ),
    AttemptStatus.SUCCEEDED: frozenset({AttemptStatus.REJECTED}),
    AttemptStatus.FAILED: frozenset(),
    AttemptStatus.LOST: frozenset(),
    AttemptStatus.CANCELLED: frozenset(),
    AttemptStatus.REJECTED: frozenset(),
    AttemptStatus.PREEMPTED: frozenset(),
}

_MACHINES: dict[type[enum.Enum], dict] = {
    JobStatus: JOB_TRANSITIONS,
    TaskStatus: TASK_TRANSITIONS,
    AttemptStatus: ATTEMPT_TRANSITIONS,
}


class InvalidTransition(Exception):
    def __init__(self, entity: object, current: enum.Enum, target: enum.Enum):
        super().__init__(f"{type(entity).__name__}: {current.value} -> {target.value} is not allowed")
        self.current = current
        self.target = target


def can_transition(current: enum.Enum, target: enum.Enum) -> bool:
    machine = _MACHINES[type(current)]
    return target in machine[current]


def transition(entity, target: enum.Enum) -> bool:
    """Move ``entity.status`` to ``target``.

    Returns False when the entity already has that status (idempotent no-op) and raises
    :class:`InvalidTransition` when the move is not allowed.
    """
    current = entity.status
    if not isinstance(current, type(target)):
        current = type(target)(current)
    if current == target:
        return False
    if not can_transition(current, target):
        raise InvalidTransition(entity, current, target)
    entity.status = target
    return True
