"""The work one node sees: what it runs now and the pending groups it could take.

A pending group belongs to the node's queue when the node would accept it while idle: the same
placement rules the scheduler applies (capability, access, pool, selectors, taints, hardware,
verification limits), only checked against the node's whole capacity instead of what is free
now. Billing and guest quotas, which may still keep a group off other users' nodes, are not
evaluated here.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy.orm import Session

from xgpu.authz.policy import usable_server_ids_via_groups
from xgpu.compute.live import active_workloads
from xgpu.compute.models import Server
from xgpu.compute.pools import allowed_pool_ids_for_users
from xgpu.compute.schemas import ActiveWorkloadSchema
from xgpu.config import get_settings
from xgpu.identity.models import User
from xgpu.jobs.domain import JobStatus, TaskStatus
from xgpu.jobs.models import Job, TaskGroup
from xgpu.scheduling.placement import diagnose_candidate
from xgpu.scheduling.reconciler import candidate_of, group_requirements
from xgpu.verification.limits import group_limits
from xgpu.workloads.base import WorkloadError

QUEUE_SCAN_LIMIT = 500


@dataclass(frozen=True)
class QueuedWork:
    """A pending group this node could run. Another user's job shows no id: only its shape."""

    own: bool
    job_id: str | None
    workload_type: str
    tasks: int
    priority: int
    created_at: datetime
    pending_detail: str | None


@dataclass(frozen=True)
class NodeWork:
    active: list[ActiveWorkloadSchema]
    queue: list[QueuedWork]


def node_work(db: Session, server: Server, *, limit: int = 50) -> NodeWork:
    return NodeWork(active=active_workloads(db, [server.id])[server.id], queue=node_queue(db, server, limit=limit))


def node_queue(db: Session, server: Server, *, limit: int = 50) -> list[QueuedWork]:
    """Pending groups ``server`` could take, in the scheduler's order (priority, then age)."""
    groups = (
        db.query(TaskGroup)
        .join(Job, Job.id == TaskGroup.job_id)
        .filter(
            TaskGroup.status == TaskStatus.PENDING,
            Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            Job.cancel_requested.is_(False),
            Job.workload_type.in_(list(server.capabilities or [])),
        )
        .order_by(Job.priority.desc(), Job.created_at, TaskGroup.index)
        .limit(QUEUE_SCAN_LIMIT)
        .all()
    )
    if not groups:
        return []
    owners = {group.job.user_id for group in groups}
    users = {u.id: u for u in db.query(User).filter(User.id.in_(owners)).all()}
    pools = {server.pool.id: server.pool} if server.pool is not None else {}
    allowed_pools = allowed_pool_ids_for_users(db, pools, users)
    via_groups = {owner: server.id in usable_server_ids_via_groups(db, owner) for owner in owners}
    idle = candidate_of(server)
    min_reputation = get_settings().min_reputation

    queue: list[QueuedWork] = []
    for group in groups:
        job = group.job
        try:
            requirements, placement = group_requirements(group)
        except (WorkloadError, ValueError):
            continue
        candidate = replace(
            idle,
            in_user_groups=via_groups[job.user_id],
            pool_access_allowed=server.pool_id is None or server.pool_id in allowed_pools.get(job.user_id, set()),
        )
        limits = replace(group_limits(group, min_reputation), placement=placement)
        if diagnose_candidate(candidate, user_id=job.user_id, workload=job.workload_type, req=requirements, limits=limits):
            continue
        own = job.user_id == server.user_id
        queue.append(
            QueuedWork(
                own=own,
                job_id=job.id if own else None,
                workload_type=job.workload_type,
                tasks=group.size,
                priority=job.priority or 0,
                created_at=job.created_at,
                pending_detail=group.pending_detail if own else None,
            )
        )
        if len(queue) >= limit:
            break
    return queue
