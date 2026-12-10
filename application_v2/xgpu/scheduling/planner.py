"""Dry-run placement planner & job placement explanation service (S04).

Reuses the scheduler's exact candidate loader, quota/credit checks and ``evaluate_placement``
policy engine so the frontend and API never duplicate scheduling logic (DRY).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from xgpu.authz.policy import usable_server_ids_via_groups
from xgpu.billing import service as billing
from xgpu.compute.pools import allowed_pool_ids_for_users
from xgpu.config import get_settings
from xgpu.identity.models import User
from xgpu.jobs.domain import TaskStatus
from xgpu.jobs.models import Job
from xgpu.quotas import GuestQuota
from xgpu.scheduling.adapters import AgentPoolPlacementAdapter
from xgpu.scheduling.placement import Constraints, evaluate_placement
from xgpu.scheduling.reconciler import load_candidates
from xgpu.scheduling.selectors import PlacementConstraints
from xgpu.storage.base import Storage
from xgpu.verification.limits import group_limits
from xgpu.workloads.base import WorkloadError, get_workload


def _prepare_candidates_for_user(
    db: Session, user: User, now: datetime
) -> list:
    settings = get_settings()
    servers, pools_by_id = load_candidates(db, now, settings.heartbeat_timeout_seconds)
    group_ids = usable_server_ids_via_groups(db, user.id)
    allowed_pools = allowed_pool_ids_for_users(db, pools_by_id, {user.id: user}).get(user.id, set())
    candidates = []
    for server, candidate in servers.values():
        candidate.in_user_groups = candidate.server_id in group_ids
        candidate.pool_access_allowed = server.pool_id is None or server.pool_id in allowed_pools
        candidates.append(candidate)
    return candidates


def plan_job_placement(
    db: Session,
    storage: Storage,
    user: User,
    *,
    workload_type: str,
    raw_params: dict[str, Any],
    placement: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Dry-run placement plan before submitting a job (no database writes)."""
    now = now or datetime.utcnow()
    settings = get_settings()
    workload = get_workload(workload_type)
    if workload.internal:
        raise WorkloadError(f"{workload_type} is started by the platform, not submitted as a job")
    try:
        parsed_placement = PlacementConstraints.from_dict(placement)
    except ValueError as exc:
        raise WorkloadError(f"Invalid placement constraints: {exc}") from exc
    params = workload.validate(db, user, raw_params or {})
    try:
        requirements = workload.requirements(params)
    except ValueError as exc:
        raise WorkloadError(f"Invalid resource requirements: {exc}") from exc
    resolved = workload.resolve(db, params, storage)
    groups = workload.plan(params, resolved)
    gang_size = max((len(g.tasks) for g in groups), default=1)

    candidates = _prepare_candidates_for_user(db, user, now)
    credit = billing.balances(db, {user.id}) if settings.billing else {}
    guests = GuestQuota(db, {user.id})
    has_credits = billing.may_use_other_nodes(credit, user.id)
    has_quota = guests.allows(user.id, gang_size)
    limits = Constraints(
        min_reputation=settings.min_reputation,
        own_nodes_only=not (has_credits and has_quota),
        placement=parsed_placement,
        credits_blocked=not has_credits,
        quota_blocked=not has_quota,
    )
    _chosen, decision = evaluate_placement(
        candidates,
        size=gang_size,
        user_id=user.id,
        workload=workload.name,
        req=requirements,
        limits=limits,
    )
    adapter = AgentPoolPlacementAdapter()
    return {
        "workload_type": workload.name,
        "group_count": len(groups),
        "gang_size": gang_size,
        "requirements": parsed_placement.effective_requirements(requirements).to_wire(),
        "placement": parsed_placement.to_dict(),
        "backend_plan": adapter.translate(parsed_placement, requirements),
        "decision": decision.to_dict(),
    }


def explain_job_placement(
    db: Session,
    job: Job,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return persisted per-group pending reasons plus a live dry-run evaluation for pending groups (S04)."""
    now = now or datetime.utcnow()
    settings = get_settings()
    owner = db.get(User, job.user_id)
    workload = get_workload(job.workload_type)
    requirements = workload.requirements(workload.parse(job.params))
    parsed_placement = PlacementConstraints.from_dict(job.placement)

    pending_groups = [g for g in job.groups if g.status == TaskStatus.PENDING]
    candidates = _prepare_candidates_for_user(db, owner, now) if (pending_groups and owner is not None) else []
    credit = billing.balances(db, {job.user_id}) if (pending_groups and settings.billing) else {}
    guests = GuestQuota(db, {job.user_id}) if pending_groups else None

    group_reports: list[dict[str, Any]] = []
    for group in job.groups:
        live_decision = None
        if group.status == TaskStatus.PENDING and owner is not None and guests is not None:
            has_credits = billing.may_use_other_nodes(credit, job.user_id)
            has_quota = guests.allows(job.user_id, group.size)
            base_limits = group_limits(group, settings.min_reputation)
            limits = Constraints(
                exclude_servers=base_limits.exclude_servers,
                exclude_owners=base_limits.exclude_owners,
                min_reputation=base_limits.min_reputation,
                own_nodes_only=not (has_credits and has_quota),
                placement=parsed_placement,
                credits_blocked=not has_credits,
                quota_blocked=not has_quota,
            )
            _chosen, decision = evaluate_placement(
                candidates,
                size=group.size,
                user_id=job.user_id,
                workload=workload.name,
                req=requirements,
                limits=limits,
            )
            live_decision = decision.to_dict()
        group_reports.append(
            {
                "group_id": group.id,
                "index": group.index,
                "size": group.size,
                "status": group.status.value if hasattr(group.status, "value") else group.status,
                "site": group.site,
                "pending_reason": group.pending_reason,
                "pending_detail": group.pending_detail,
                "pending_histogram": group.pending_histogram or {},
                "last_schedule_attempt_at": group.last_schedule_attempt_at,
                "live_decision": live_decision,
            }
        )

    return {
        "job_id": job.id,
        "status": job.status.value if hasattr(job.status, "value") else job.status,
        "placement": parsed_placement.to_dict(),
        "requirements": parsed_placement.effective_requirements(requirements).to_wire(),
        "groups": group_reports,
    }
