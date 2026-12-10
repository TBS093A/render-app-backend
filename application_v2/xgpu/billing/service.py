"""The credit ledger & allocation-based usage metering (B01).

Metering (a reconciler step) turns the time attempts spent on other users' nodes into:
1. An immutable ``PriceSnapshot`` captured once per attempt from the highest-specificity active
   ``RateCard`` (or the global default price list).
2. An idempotent ``AllocationUsage`` slice billed strictly for the **allocated GPUs** of the
   attempt (``len(attempt.allocated_gpu_uuids)``), separating ``user_charge``, ``provider_cost``,
   and ``platform_margin``.
3. Corresponding ledger lines in ``credit_entries``: the job's owner pays ``USAGE`` (-user_charge),
   the node's owner earns ``EARNING`` (+provider_cost).

Time on one's own node is free and only advances ``attempts.metered_until``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from xgpu.billing.models import AllocationUsage, CreditEntry, EntryKind, PriceSnapshot, RateCard
from xgpu.billing.pricing import (
    RateCardCandidate,
    Rates,
    ResolvedRate,
    compute_slice_amounts,
    resolve_rate,
)
from xgpu.compute.models import Server
from xgpu.config import Settings, get_settings
from xgpu.jobs.models import Attempt, Job, Task
from xgpu.workloads.base import WorkloadError, get_workload

ZERO = Decimal("0")


def rates(settings: Settings | None = None) -> Rates:
    settings = settings or get_settings()
    return Rates(
        gpu_hour=Decimal(str(settings.credits_per_gpu_hour)),
        cpu_hour=Decimal(str(settings.credits_per_cpu_hour)),
        provider_share=Decimal(str(settings.provider_share)),
    )


def balance(db: Session, user_id: int) -> Decimal:
    return balances(db, [user_id])[user_id]


def balances(db: Session, user_ids: Iterable[int]) -> dict[int, Decimal]:
    ids = set(user_ids)
    if not ids:
        return {}
    rows = (
        db.query(CreditEntry.user_id, func.sum(CreditEntry.amount))
        .filter(CreditEntry.user_id.in_(ids))
        .group_by(CreditEntry.user_id)
        .all()
    )
    found = {user_id: Decimal(total or 0) for user_id, total in rows}
    return {user_id: found.get(user_id, ZERO) for user_id in ids}


def add_entry(db: Session, user_id: int, kind: EntryKind, amount: Decimal, now: datetime, **details) -> CreditEntry:
    entry = CreditEntry(user_id=user_id, kind=kind, amount=amount, created_at=now, **details)
    db.add(entry)
    return entry


def grant_signup_credits(db: Session, user_id: int, now: datetime) -> None:
    amount = Decimal(str(get_settings().signup_credits))
    if amount > 0:
        add_entry(db, user_id, EntryKind.GRANT, amount, now, note="sign-up credits")


def may_use_other_nodes(balances_by_user: dict[int, Decimal], user_id: int) -> bool:
    return not get_settings().billing or balances_by_user.get(user_id, ZERO) > 0


# --- metering ------------------------------------------------------------------------------------


def _unmetered(db: Session) -> list[Attempt]:
    """Started attempts with time not billed yet: running ones, and finished ones whose mark is
    behind their end."""
    return (
        db.query(Attempt)
        .filter(
            Attempt.started_at.isnot(None),
            or_(
                Attempt.finished_at.is_(None),
                Attempt.metered_until.is_(None),
                Attempt.metered_until < Attempt.finished_at,
            ),
        )
        .with_for_update(of=Attempt, skip_locked=True)
        .limit(1000)
        .all()
    )


def _gpu_task(job: Job, cache: dict[str, bool]) -> bool:
    if job.id not in cache:
        try:
            workload = get_workload(job.workload_type)
            cache[job.id] = workload.requirements(workload.parse(job.params)).gpu
        except (WorkloadError, ValueError):
            cache[job.id] = True
    return cache[job.id]


def _active_rate_cards(db: Session, now: datetime) -> list[RateCardCandidate]:
    rows = (
        db.query(RateCard)
        .filter(RateCard.is_active.is_(True), RateCard.effective_from <= now)
        .all()
    )
    return [
        RateCardCandidate(
            id=r.id,
            version=r.version,
            pool_id=r.pool_id,
            provider_user_id=r.provider_user_id,
            gpu_sku=r.gpu_sku,
            user_gpu_hour=Decimal(r.user_gpu_hour),
            user_cpu_hour=Decimal(r.user_cpu_hour),
            provider_gpu_hour=Decimal(r.provider_gpu_hour),
            provider_cpu_hour=Decimal(r.provider_cpu_hour),
        )
        for r in rows
    ]


def _allocated_gpu_names(attempt: Attempt, server: Server) -> list[str]:
    """Names of the specific GPUs allocated to ``attempt`` (falls back to server GPU list)."""
    allocated = set(attempt.allocated_gpu_uuids or [])
    devices = server.gpu_devices()
    if allocated:
        matched = [g.name for g in devices if g.uuid in allocated]
        if matched:
            return matched
    return [g.name for g in devices]


def _allocated_gpu_count(attempt: Attempt, *, gpu_task: bool, server: Server) -> int:
    """Count of GPUs actually reserved by ``attempt`` (B01: never bills idle host GPUs!)."""
    if not gpu_task:
        return 0
    if attempt.allocated_gpu_uuids:
        return len(attempt.allocated_gpu_uuids)
    # Legacy attempts created before R02 without allocated_gpu_uuids: bill 1 GPU (not whole host)
    return 1


def _get_or_capture_snapshot(
    db: Session,
    attempt: Attempt,
    server: Server,
    cards: list[RateCardCandidate],
    fallback: Rates,
    now: datetime,
) -> tuple[PriceSnapshot, ResolvedRate]:
    existing = db.query(PriceSnapshot).filter(PriceSnapshot.attempt_id == attempt.id).first()
    if existing is not None:
        return existing, ResolvedRate(
            rate_card_id=existing.rate_card_id,
            rate_card_version=existing.rate_card_version,
            gpu_sku=existing.gpu_sku,
            pool_id=existing.pool_id,
            user_gpu_hour=Decimal(existing.user_gpu_hour),
            user_cpu_hour=Decimal(existing.user_cpu_hour),
            provider_gpu_hour=Decimal(existing.provider_gpu_hour),
            provider_cpu_hour=Decimal(existing.provider_cpu_hour),
        )
    resolved = resolve_rate(
        cards,
        pool_id=server.pool_id,
        provider_user_id=server.user_id,
        gpu_names=_allocated_gpu_names(attempt, server),
        fallback=fallback,
    )
    snap = PriceSnapshot(
        attempt_id=attempt.id,
        rate_card_id=resolved.rate_card_id,
        rate_card_version=resolved.rate_card_version,
        gpu_sku=resolved.gpu_sku,
        pool_id=resolved.pool_id,
        user_gpu_hour=resolved.user_gpu_hour,
        user_cpu_hour=resolved.user_cpu_hour,
        provider_gpu_hour=resolved.provider_gpu_hour,
        provider_cpu_hour=resolved.provider_cpu_hour,
        captured_at=now,
    )
    db.add(snap)
    db.flush()
    return snap, resolved


def meter_usage(db: Session, now: datetime) -> int:
    """Reconciler step: bills the new allocated time of every started attempt; returns ledger lines written."""
    settings = get_settings()
    fallback_rates = rates(settings)
    interval = timedelta(seconds=settings.metering_interval_seconds)
    attempts = _unmetered(db)
    if not attempts:
        return 0
    cards = _active_rate_cards(db, now)
    gpu_tasks: dict[str, bool] = {}
    written = 0
    for attempt in attempts:
        start = attempt.metered_until or attempt.started_at
        end = attempt.finished_at or now
        if end <= start or (attempt.finished_at is None and end - start < interval):
            continue  # nothing new, or a running attempt's slice is not long enough yet
        # Extra idempotency check against allocation_usage slice key
        already = (
            db.query(AllocationUsage.id)
            .filter(
                AllocationUsage.attempt_id == attempt.id,
                AllocationUsage.period_start == start,
                AllocationUsage.period_end == end,
            )
            .first()
        )
        attempt.metered_until = end
        if already is not None:
            continue
        task: Task = attempt.task
        job: Job = task.job
        server: Server | None = attempt.server
        if server is None or server.user_id == job.user_id:
            continue  # one's own node (or a node deleted since): free
        seconds = (end - start).total_seconds()
        is_gpu = _gpu_task(job, gpu_tasks)
        alloc_gpus = _allocated_gpu_count(attempt, gpu_task=is_gpu, server=server)
        snap, resolved_rate = _get_or_capture_snapshot(db, attempt, server, cards, fallback_rates, now)
        user_charge, provider_cost, platform_margin = compute_slice_amounts(
            resolved_rate,
            gpu_task=is_gpu,
            allocated_gpus=alloc_gpus,
            seconds=seconds,
        )
        if user_charge <= 0 and provider_cost <= 0:
            continue
        db.add(
            AllocationUsage(
                attempt_id=attempt.id,
                job_id=job.id,
                project_id=job.project_id,
                server_id=server.id,
                user_id=job.user_id,
                provider_user_id=server.user_id,
                price_snapshot_id=snap.id,
                period_start=start,
                period_end=end,
                seconds=seconds,
                allocated_gpus=alloc_gpus,
                allocated_cpu_cores=float(attempt.allocated_cpu_cores or 0.0),
                allocated_ram_mb=int(attempt.allocated_ram_mb or 0),
                user_charge=user_charge,
                provider_cost=provider_cost,
                platform_margin=platform_margin,
                created_at=now,
            )
        )
        details = {"job_id": job.id, "attempt_id": attempt.id, "server_id": server.id, "seconds": seconds}
        if user_charge > 0:
            add_entry(db, job.user_id, EntryKind.USAGE, -user_charge, now, **details)
            written += 1
        if provider_cost > 0:
            add_entry(db, server.user_id, EntryKind.EARNING, provider_cost, now, **details)
            written += 1
    return written
