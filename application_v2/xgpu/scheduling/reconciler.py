"""Scheduler reconciliation loop.

Each pass compares the desired state (pending task groups, leases) with the observed state
(server heartbeats) and acts:

1. attempts whose lease expired are LOST -> task retried or failed,
2. servers without a recent heartbeat go OFFLINE,
3. pending task groups are placed on servers (filter -> score, all-or-nothing gangs),
   persisting structured PendingReason diagnostics when a group cannot start (S04),
4. job statuses are re-derived; finished checks of other nodes' results get their verdict,
5. pipelines whose current job finished move on (next step submitted) or end.

Only one replica runs a pass at a time (transaction-scoped advisory lock); rows are locked with
FOR UPDATE SKIP LOCKED so agent requests are never blocked for long.
"""

from __future__ import annotations

import logging
import time
from collections import Counter as _Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sqlalchemy import func, text
from sqlalchemy.orm import Session, joinedload

from xgpu.authz.policy import usable_server_ids_via_groups
from xgpu.billing import service as billing
from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.models import ComputePool, Server, ServerStatus
from xgpu.compute.pools import allowed_pool_ids_for_users
from xgpu.config import get_settings
from xgpu.endpoints.service import scale_endpoints
from xgpu.events.outbox import emit, job_topic, server_topic
from xgpu.identity.models import User
from xgpu.jobs import service
from xgpu.jobs.domain import (
    ATTEMPT_ACTIVE,
    JOB_TERMINAL,
    AttemptStatus,
    JobStatus,
    TaskStatus,
    transition,
)
from xgpu.jobs.models import Attempt, DeviceLease, Job, Task, TaskGroup
from xgpu.observability import (
    attempt_retries,
    pending_groups_by_reason,
    pending_task_groups,
    queue_wait_seconds,
    scheduler_pass_duration,
)
from xgpu.pipelines.service import advance_pipelines
from xgpu.quotas import GuestQuota
from xgpu.scheduling.placement import Candidate, Constraints, evaluate_placement
from xgpu.scheduling.preemption import Evictions
from xgpu.scheduling.resources import ResourceCapacity
from xgpu.scheduling.selectors import PendingReason, PlacementConstraints, PlacementDecision
from xgpu.storage.base import Storage
from xgpu.sweeps.service import advance_sweeps
from xgpu.verification.limits import group_limits
from xgpu.verification.service import judge_checks
from xgpu.workloads.base import Requirements, WorkloadError, get_workload

logger = logging.getLogger(__name__)

SCHEDULER_LOCK_KEY = 0x58475055  # "XGPU"


@dataclass
class ReconcileReport:
    ran: bool = False
    lost: int = 0
    offline: int = 0
    assigned: int = 0
    finished_jobs: list[str] = field(default_factory=list)
    finished_pipelines: list[str] = field(default_factory=list)
    finished_sweeps: list[str] = field(default_factory=list)
    judged: int = 0  # checked tasks that got their verdict
    metered: int = 0  # credit ledger lines written for usage
    preempted: int = 0  # guest attempts stopped to make room (xgpu.scheduling.preemption)
    checkpoint_hard_stopped: int = 0  # attempts force-preempted after checkpoint deadline expiry (T04)
    drained_servers: int = 0  # DRAINING servers that completed draining into MAINTENANCE (S05)
    busy_endpoints: int = 0  # inference endpoints with replicas or open requests


def _try_lock(db: Session) -> bool:
    return bool(db.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": SCHEDULER_LOCK_KEY}).scalar())


def expire_leases(db: Session, storage: Storage, now: datetime) -> int:
    expired = (
        db.query(Attempt)
        .join(Task, Task.id == Attempt.task_id)
        .join(Job, Job.id == Task.job_id)
        .filter(Attempt.status.in_(list(ATTEMPT_ACTIVE)), Attempt.lease_expires_at < now)
        .order_by(Attempt.id)
        .with_for_update(of=[Attempt, Job], skip_locked=True)  # job too: see jobs.service lock order
        .all()
    )
    for attempt in expired:
        error = "lease expired (no heartbeat from the node)"
        workload_type = attempt.task.job.workload_type if attempt.task and attempt.task.job else "unknown"
        attempt_retries.labels(workload_type=workload_type, reason="lease_expired").inc()
        service.fail_attempt(db, storage, attempt, now, error, AttemptStatus.LOST)
    return len(expired)


def enforce_checkpoint_deadlines(db: Session, now: datetime) -> int:
    """Hard-stop ``CHECKPOINT_REQUESTED`` attempts whose grace deadline has expired (T04)."""
    overdue = (
        db.query(Attempt)
        .join(Task, Task.id == Attempt.task_id)
        .join(Job, Job.id == Task.job_id)
        .filter(
            Attempt.status == AttemptStatus.CHECKPOINT_REQUESTED,
            Attempt.checkpoint_deadline_at.isnot(None),
            Attempt.checkpoint_deadline_at <= now,
        )
        .order_by(Attempt.id)
        .with_for_update(of=[Attempt, Job], skip_locked=True)
        .all()
    )
    stopped = 0
    for attempt in overdue:
        if service.complete_checkpoint_preemption(db, attempt, now, hard_stop=True):
            stopped += 1
    return stopped


def advance_drains(db: Session, now: datetime) -> int:
    """Transition ``DRAINING`` servers to ``MAINTENANCE`` once zero active attempts remain (S05)."""
    draining = (
        db.query(Server)
        .filter(Server.lifecycle_state == NodeLifecycleState.DRAINING)
        .order_by(Server.id)
        .with_for_update(skip_locked=True)
        .all()
    )
    completed = 0
    for server in draining:
        active_count = (
            db.query(func.count(Attempt.id))
            .filter(Attempt.server_id == server.id, Attempt.status.in_(list(ATTEMPT_ACTIVE)))
            .scalar()
        )
        if active_count == 0:
            server.lifecycle_state = NodeLifecycleState.MAINTENANCE
            server.lifecycle_updated_at = now
            server.drain_deadline_at = None
            emit(
                db,
                server_topic(server.id),
                "server.lifecycle_changed",
                server_id=server.id,
                lifecycle_state=NodeLifecycleState.MAINTENANCE.value,
                reason=server.lifecycle_reason or "drain completed",
            )
            emit(db, server_topic(server.id), "server.drained", server_id=server.id)
            completed += 1
    return completed


def mark_offline(db: Session, now: datetime, timeout_seconds: int) -> int:
    cutoff = now - timedelta(seconds=timeout_seconds)
    stale = (
        db.query(Server)
        .filter(
            Server.status == ServerStatus.ONLINE,
            (Server.last_heartbeat_at.is_(None)) | (Server.last_heartbeat_at < cutoff),
        )
        .with_for_update(skip_locked=True)
        .all()
    )
    for server in stale:
        server.status = ServerStatus.OFFLINE
        emit(db, server_topic(server.id), "server.offline", server_id=server.id)
    return len(stale)


def load_candidates(
    db: Session, now: datetime, timeout_seconds: int
) -> tuple[dict[int, tuple[Server, Candidate]], dict[int, ComputePool]]:
    """Build Candidate snapshots for every live ONLINE & SCHEDULABLE server (S03 + S05)."""
    cutoff = now - timedelta(seconds=timeout_seconds)
    servers = (
        db.query(Server)
        .options(joinedload(Server.pool))
        .filter(
            Server.status == ServerStatus.ONLINE,
            Server.lifecycle_state == NodeLifecycleState.SCHEDULABLE,
            Server.last_heartbeat_at >= cutoff,
        )
        .order_by(Server.id)
        .all()
    )
    if not servers:
        return {}, {}
    server_ids = [s.id for s in servers]
    usage_rows = (
        db.query(
            Attempt.server_id,
            func.count(Attempt.id),
            func.coalesce(func.sum(Attempt.allocated_cpu_cores), 0.0),
            func.coalesce(func.sum(Attempt.allocated_ram_mb), 0),
        )
        .filter(Attempt.status.in_(list(ATTEMPT_ACTIVE)), Attempt.server_id.in_(server_ids))
        .group_by(Attempt.server_id)
        .all()
    )
    active_usage = {
        sid: (int(count), float(cpu or 0.0), int(ram or 0))
        for sid, count, cpu, ram in usage_rows
    }
    leased_uuids: dict[int, set[str]] = {sid: set() for sid in server_ids}
    for sid, dev_uuid in (
        db.query(DeviceLease.server_id, DeviceLease.device_uuid)
        .filter(DeviceLease.active.is_(True), DeviceLease.server_id.in_(server_ids))
        .all()
    ):
        leased_uuids[sid].add(dev_uuid)

    pools_by_id: dict[int, ComputePool] = {}
    result: dict[int, tuple[Server, Candidate]] = {}
    for server in servers:
        active, used_cpu, used_ram = active_usage.get(server.id, (0, 0.0, 0))
        if server.pool is not None:
            pools_by_id[server.pool.id] = server.pool
        result[server.id] = (
            server,
            candidate_of(server, active=active, used_cpu=used_cpu, used_ram=used_ram, leased=leased_uuids[server.id]),
        )
    return result, pools_by_id


def candidate_of(
    server: Server,
    *,
    active: int = 0,
    used_cpu: float = 0.0,
    used_ram: int = 0,
    leased: set[str] | frozenset[str] = frozenset(),
) -> Candidate:
    """The placement view of ``server`` given what it already runs (by default: idle)."""
    devices = server.gpu_devices()
    free_devices = tuple(g for g in devices if g.uuid not in leased)
    total_cpu = server.cpu_cores_total
    total_ram = server.ram_mb_total
    capacity = ResourceCapacity(
        total_cpu_cores=total_cpu,
        free_cpu_cores=max(0.0, total_cpu - used_cpu),
        total_ram_mb=total_ram,
        free_ram_mb=max(0, total_ram - used_ram),
        gpus=devices,
        free_gpus=free_devices,
    )
    pool = server.pool
    return Candidate(
        server_id=server.id,
        owner_id=server.user_id,
        site=server.site or "default",
        is_shared=bool(server.is_shared),
        capabilities=frozenset(server.capabilities or []),
        free_slots=max(0, (server.tasks_limit or 1) - active),
        active=active,
        gpu_memory_mb=capacity.max_free_gpu_memory_mb,
        reputation=server.reputation,
        address=server.address,
        capacity=capacity,
        pool_name=pool.name if pool is not None else None,
        pool_workload_kind=pool.workload_kind.value if pool is not None else "general",
        pool_access_allowed=True,
        region=server.effective_region,
        labels=server.effective_labels,
        taints=server.effective_taints,
    )


def group_requirements(group: TaskGroup) -> tuple[Requirements, PlacementConstraints]:
    """What a pending group needs from a node (raises WorkloadError / ValueError on bad params)."""
    job = group.job
    workload = get_workload(job.workload_type)
    requirements = workload.requirements(workload.parse(job.params))
    if group.min_gpu_memory_mb_override:
        requirements = replace(
            requirements,
            min_gpu_memory_mb=max(int(requirements.min_gpu_memory_mb or 0), int(group.min_gpu_memory_mb_override)),
        )
    return requirements, PlacementConstraints.from_dict(job.placement)


def _candidates(db: Session, now: datetime, timeout_seconds: int) -> dict[int, tuple[Server, Candidate]]:
    servers, _pools = load_candidates(db, now, timeout_seconds)
    return servers


def _build_constraints(
    group: TaskGroup,
    *,
    min_reputation: float,
    has_credits: bool,
    has_quota: bool,
    placement: PlacementConstraints,
) -> Constraints:
    limits = group_limits(group, min_reputation)
    own_only = not (has_credits and has_quota)
    return replace(
        limits,
        own_nodes_only=own_only,
        placement=placement,
        credits_blocked=not has_credits,
        quota_blocked=not has_quota,
    )


def _record_pending_decision(db: Session, group: TaskGroup, decision: PlacementDecision, now: datetime) -> None:
    """Persist structured pending diagnostics on ``group`` and emit an outbox event on reason changes (S04)."""
    new_reason = decision.pending_reason.value if decision.pending_reason else None
    previous_reason = group.pending_reason
    group.pending_reason = new_reason
    group.pending_detail = decision.detail
    group.pending_histogram = dict(decision.unmet_requirements)
    group.last_schedule_attempt_at = now
    if new_reason != previous_reason:
        emit(
            db,
            job_topic(group.job_id),
            "group.pending_reason_changed",
            job_id=group.job_id,
            group_id=group.id,
            previous_reason=previous_reason,
            pending_reason=new_reason,
            detail=decision.detail,
            unmet_requirements=dict(decision.unmet_requirements),
        )


def _clear_pending_decision(group: TaskGroup, now: datetime) -> None:
    group.pending_reason = None
    group.pending_detail = None
    group.pending_histogram = None
    group.retry_after_at = None
    group.last_schedule_attempt_at = now


def assign_pending(
    db: Session,
    storage: Storage,
    now: datetime,
    lease_seconds: int,
    timeout_seconds: int,
    min_reputation: float = 0.0,
    preemption: bool = False,
    telemetry_store=None,
) -> tuple[int, int]:
    """Place pending groups; returns (tasks assigned, guest attempts preempted for them)."""
    from xgpu.telemetry.sql_store import SqlTelemetryStore
    from xgpu.telemetry.tracing import child_context, record_span

    servers, pools_by_id = load_candidates(db, now, timeout_seconds)
    groups = (
        db.query(TaskGroup)
        .join(Job, Job.id == TaskGroup.job_id)
        .filter(
            TaskGroup.status == TaskStatus.PENDING,
            Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            Job.cancel_requested.is_(False),
        )
        .order_by(Job.priority.desc(), Job.created_at, TaskGroup.index)
        .with_for_update(of=[TaskGroup, Job], skip_locked=True)
        .limit(500)
        .all()
    )
    if not groups:
        pending_task_groups.set(0)
        for reason in PendingReason:
            pending_groups_by_reason.labels(reason=reason.value).set(0)
        return 0, 0
    if preemption and servers:
        live_owner_ids = {s.user_id for s, _c in servers.values()}
        groups.sort(
            key=lambda g: (
                -(g.job.priority or 0),
                g.job.user_id not in live_owner_ids,
                g.job.created_at,
                g.index,
            )
        )
    owners = {group.job.user_id for group in groups}
    users_by_id = {u.id: u for u in db.query(User).filter(User.id.in_(owners)).all()}
    allowed_pools_by_user = allowed_pool_ids_for_users(db, pools_by_id, users_by_id)
    credit = billing.balances(db, owners) if get_settings().billing else {}
    guests = GuestQuota(db, owners)
    evictions = Evictions(db, list(servers) if preemption and servers else [])
    group_access_cache: dict[int, set[int]] = {}
    assigned = preempted = 0
    pending_reason_counts: _Counter[str] = _Counter()
    remaining_pending = 0
    span_store = telemetry_store
    for group in groups:
        job = group.job
        if group.retry_after_at is not None and group.retry_after_at > now:
            group.pending_detail = f"Waiting for retry backoff until {group.retry_after_at.isoformat()}Z"
            group.last_schedule_attempt_at = now
            remaining_pending += 1
            continue
        try:
            workload = get_workload(job.workload_type)
            requirements, placement = group_requirements(group)
        except (WorkloadError, ValueError) as exc:
            logger.error("Job %s has invalid workload/params/placement: %s", job.id, exc)
            continue
        if job.user_id not in group_access_cache:
            group_access_cache[job.user_id] = usable_server_ids_via_groups(db, job.user_id)
        group_ids = group_access_cache[job.user_id]
        allowed_pools = allowed_pools_by_user.get(job.user_id, set())
        candidates: list[Candidate] = []
        for server, candidate in servers.values():
            candidate.in_user_groups = candidate.server_id in group_ids
            candidate.pool_access_allowed = server.pool_id is None or server.pool_id in allowed_pools
            candidates.append(candidate)

        has_credits = billing.may_use_other_nodes(credit, job.user_id)
        has_quota = guests.allows(job.user_id, group.size)
        limits = _build_constraints(
            group,
            min_reputation=min_reputation,
            has_credits=has_credits,
            has_quota=has_quota,
            placement=placement,
        )
        effective_req = placement.effective_requirements(requirements)

        chosen, decision = evaluate_placement(
            candidates,
            size=group.size,
            user_id=job.user_id,
            workload=workload.name,
            req=requirements,
            limits=limits,
        )
        if not chosen and evictions:
            # Room only by stopping guests: place as if they had stopped, then stop just enough.
            urgency = {"user_id": job.user_id, "priority": job.priority or 0}
            evict_chosen, _evict_decision = evaluate_placement(
                evictions.with_room(candidates, **urgency),
                size=group.size,
                user_id=job.user_id,
                workload=workload.name,
                req=requirements,
                limits=limits,
            )
            if evict_chosen:
                chosen = [servers[c.server_id][1] for c in evict_chosen]
                outcome = evictions.make_room(
                    chosen, now=now, reason=f"preempted by job {job.id}", req=effective_req, **urgency
                )
                preempted += outcome.preempted_now
                if outcome.waiting_for_checkpoint:
                    waiting_decision = replace(
                        decision,
                        detail="Waiting for preempted workload checkpoint before starting",
                    )
                    _record_pending_decision(db, group, waiting_decision, now)
                    remaining_pending += 1
                    if waiting_decision.pending_reason is not None:
                        pending_reason_counts[waiting_decision.pending_reason.value] += 1
                    continue
        if not chosen:
            _record_pending_decision(db, group, decision, now)
            remaining_pending += 1
            if decision.pending_reason is not None:
                pending_reason_counts[decision.pending_reason.value] += 1
            continue  # all-or-nothing: wait until enough nodes are free

        tasks = sorted((t for t in group.tasks if t.status == TaskStatus.PENDING), key=lambda t: t.rank)
        if len(tasks) != len(chosen):
            # Some members already finished (e.g. a gang member succeeded before a peer failed).
            chosen = chosen[: len(tasks)]
        for task, candidate in zip(tasks, chosen):
            assert candidate.capacity is not None
            selected_gpus = candidate.capacity.select_gpus(effective_req)
            if selected_gpus is None:
                # Defensive guard: should never happen because placement checked fits().
                continue
            gpu_uuids = [g.uuid for g in selected_gpus]
            sched_trace = child_context(job.traceparent)
            attempt = Attempt(
                task_id=task.id,
                server_id=candidate.server_id,
                status=AttemptStatus.ASSIGNED,
                assigned_at=now,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                allocated_cpu_cores=float(effective_req.cpu_cores),
                allocated_ram_mb=int(effective_req.ram_mb),
                allocated_gpu_uuids=gpu_uuids,
                traceparent=sched_trace.traceparent if sched_trace is not None else None,
            )
            db.add(attempt)
            db.flush()  # materialise attempt.id for DeviceLease FK & partial unique index enforcement
            if sched_trace is not None:
                if span_store is None:
                    span_store = SqlTelemetryStore()
                wait_ms = max(0.0, (now - job.created_at).total_seconds() * 1000.0) if job.created_at else 0.0
                record_span(
                    span_store,
                    trace_id=sched_trace.trace_id,
                    span_id=sched_trace.span_id,
                    parent_span_id=sched_trace.parent_span_id,
                    service="xgpu-scheduler",
                    name="scheduler.assign",
                    project_id=job.project_id,
                    status="OK",
                    attributes={
                        "job_id": job.id,
                        "task_id": task.id,
                        "attempt_id": attempt.id,
                        "server_id": candidate.server_id,
                    },
                    started_at=now,
                    duration_ms=round(wait_ms, 3),
                )
            for gpu in selected_gpus:
                db.add(
                    DeviceLease(
                        attempt_id=attempt.id,
                        server_id=candidate.server_id,
                        device_uuid=gpu.uuid,
                        device_index=gpu.index,
                        device_name=gpu.name,
                        memory_mb=gpu.memory_mb,
                        active=True,
                        leased_at=now,
                    )
                )
            task.attempts += 1
            transition(task, TaskStatus.ASSIGNED)
            candidate.free_slots -= 1
            candidate.active += 1
            candidate.capacity = candidate.capacity.reserve(
                cpu_cores=effective_req.cpu_cores,
                ram_mb=effective_req.ram_mb,
                gpu_uuids=gpu_uuids,
            )
            candidate.gpu_memory_mb = candidate.capacity.max_free_gpu_memory_mb
            assigned += 1
            emit(
                db,
                job_topic(job.id),
                "task.assigned",
                task_id=task.id,
                server_id=candidate.server_id,
                gpu_uuids=gpu_uuids,
            )
        guests.take(job.user_id, sum(1 for candidate in chosen if candidate.owner_id != job.user_id))
        _clear_pending_decision(group, now)
        if job.created_at is not None:
            wait_s = max(0.0, (now - job.created_at).total_seconds())
            queue_wait_seconds.labels(workload_type=workload.name).observe(wait_s)
        transition(group, TaskStatus.ASSIGNED)
        group.site = chosen[0].site
        service.aggregate_job(db, storage, job, now)
    pending_task_groups.set(remaining_pending)
    for reason in PendingReason:
        pending_groups_by_reason.labels(reason=reason.value).set(pending_reason_counts.get(reason.value, 0))
    return assigned, preempted


def aggregate_active_jobs(db: Session, storage: Storage, now: datetime) -> list[str]:
    finished = []
    jobs = (
        db.query(Job)
        .filter(Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
        .with_for_update(skip_locked=True)
        .limit(500)
        .all()
    )
    for job in jobs:
        if job.cancel_requested:
            service.cancel_job(db, job, now)
        else:
            service.aggregate_job(db, storage, job, now)
        if job.status in JOB_TERMINAL:
            finished.append(job.id)
    return finished


def reconcile(db: Session, storage: Storage, now: datetime | None = None, *, telemetry_store=None) -> ReconcileReport:
    """One scheduler pass inside the caller's transaction."""
    settings = get_settings()
    now = now or datetime.utcnow()
    report = ReconcileReport()
    if not _try_lock(db):
        return report
    started = time.perf_counter()
    report.ran = True
    try:
        from xgpu.billing.budgets import evaluate_active_project_budgets

        report.metered = billing.meter_usage(db, now)
        evaluate_active_project_budgets(db, now)
        report.checkpoint_hard_stopped = enforce_checkpoint_deadlines(db, now)
        report.lost = expire_leases(db, storage, now)
        report.drained_servers = advance_drains(db, now)
        report.offline = mark_offline(db, now, settings.heartbeat_timeout_seconds)
        report.assigned, report.preempted = assign_pending(
            db,
            storage,
            now,
            settings.lease_seconds,
            settings.heartbeat_timeout_seconds,
            settings.min_reputation,
            settings.preemption,
            telemetry_store=telemetry_store,
        )
        report.finished_jobs = aggregate_active_jobs(db, storage, now)
        db.flush()
        report.judged = judge_checks(db, storage, now)
        db.flush()
        report.finished_pipelines = advance_pipelines(db, storage, now)
        db.flush()
        report.finished_sweeps = advance_sweeps(db, storage, now)
        db.flush()
        report.busy_endpoints = scale_endpoints(db, storage, now)
        return report
    finally:
        scheduler_pass_duration.observe(max(0.0, time.perf_counter() - started))


def run_once(storage: Storage, now: datetime | None = None, *, telemetry_store=None) -> ReconcileReport:
    from xgpu.db import unit_of_work

    with unit_of_work() as db:
        return reconcile(db, storage, now, telemetry_store=telemetry_store)


__all__ = ["ReconcileReport", "load_candidates", "reconcile", "run_once"]
