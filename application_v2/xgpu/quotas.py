"""Per-user limits: how high a user may raise priority, and how many tasks they may run at once
on other users' nodes ("guest" tasks).

Priority decides the order of the queue and, with preemption, who gets a busy node, so raising
it is a privilege: up to ``XGPU_MAX_USER_PRIORITY`` (0) for users, ``XGPU_MAX_PRO_PRIORITY``
(50) for PRO_USER, 100 for admins. ``users.max_priority`` overrides it per user. Lowering
priority is always allowed.

``XGPU_MAX_GUEST_TASKS`` (0: unlimited) caps a user's active attempts on other users' nodes, so
one user cannot take every shared node; ``users.max_guest_tasks`` overrides it per user. Their
own nodes are never limited.
"""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from xgpu.compute.models import Server
from xgpu.config import get_settings
from xgpu.identity.models import User, UserRole
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.jobs.models import Attempt, Job, Task
from xgpu.workloads.base import WorkloadError

ADMIN_PRIORITY = 100


def max_priority(user: User) -> int:
    if user.max_priority is not None:
        return user.max_priority
    if user.is_admin:
        return ADMIN_PRIORITY
    settings = get_settings()
    return settings.max_pro_priority if user.role == UserRole.PRO_USER else settings.max_user_priority


def check_priority(user: User, priority: int) -> None:
    allowed = max_priority(user)
    if priority > allowed:
        raise WorkloadError(f"Priority {priority} is above your limit ({allowed})", status_code=403)


def guest_limit(user: User) -> int | None:
    """Active attempts allowed on other users' nodes; None: unlimited."""
    limit = user.max_guest_tasks if user.max_guest_tasks is not None else get_settings().max_guest_tasks
    return limit or None


def active_guest_tasks(db: Session, user_ids: set[int]) -> dict[int, int]:
    """Active attempts per user on nodes the user does not own."""
    if not user_ids:
        return {}
    rows = (
        db.query(Job.user_id, func.count(Attempt.id))
        .join(Task, Task.job_id == Job.id)
        .join(Attempt, Attempt.task_id == Task.id)
        .join(Server, Server.id == Attempt.server_id)
        .filter(Job.user_id.in_(user_ids), Attempt.status.in_(list(ATTEMPT_ACTIVE)), Server.user_id != Job.user_id)
        .group_by(Job.user_id)
        .all()
    )
    found = dict(rows)
    return {user_id: found.get(user_id, 0) for user_id in user_ids}


class GuestQuota:
    """What the scheduler may still place on other users' nodes in one pass, per user."""

    def __init__(self, db: Session, user_ids: set[int]) -> None:
        users = db.query(User).filter(User.id.in_(user_ids)).all() if user_ids else []
        self.limits = {user.id: guest_limit(user) for user in users}
        self.used = active_guest_tasks(db, {uid for uid, limit in self.limits.items() if limit is not None})

    def allows(self, user_id: int, tasks: int) -> bool:
        limit = self.limits.get(user_id)
        return limit is None or self.used.get(user_id, 0) + tasks <= limit

    def take(self, user_id: int, tasks: int) -> None:
        if self.limits.get(user_id) is not None:
            self.used[user_id] = self.used.get(user_id, 0) + tasks
