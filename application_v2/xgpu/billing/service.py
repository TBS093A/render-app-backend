"""The credit ledger: balances, grants and usage metering.

Metering (a reconciler step) turns the time attempts spent on other users' nodes into ledger
lines: the job's owner pays (USAGE), the node's owner earns their share (EARNING). Each attempt
remembers how far it was billed (``attempts.metered_until``), so a pass bills only new time and a
restart never bills twice. Time on one's own node is free and only moves the mark.

With ``XGPU_BILLING`` on, a user whose balance is not positive gets no new work placed on other
users' nodes (``own_nodes_only``); their own nodes keep working for them. Running attempts are
not stopped.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from xgpu.billing.models import CreditEntry, EntryKind
from xgpu.billing.pricing import Rates, charge, earning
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


def meter_usage(db: Session, now: datetime) -> int:
    """Reconciler step: bills the new time of every started attempt; returns the lines written."""
    settings = get_settings()
    price_list = rates(settings)
    interval = timedelta(seconds=settings.metering_interval_seconds)
    gpu_tasks: dict[str, bool] = {}
    written = 0
    for attempt in _unmetered(db):
        start = attempt.metered_until or attempt.started_at
        end = attempt.finished_at or now
        if end <= start or (attempt.finished_at is None and end - start < interval):
            continue  # nothing new, or a running attempt's slice is not long enough yet
        attempt.metered_until = end
        task: Task = attempt.task
        job: Job = task.job
        server: Server | None = attempt.server
        if server is None or server.user_id == job.user_id:
            continue  # one's own node (or a node deleted since): free
        seconds = (end - start).total_seconds()
        hourly = price_list.hourly(gpu_task=_gpu_task(job, gpu_tasks), node_gpus=len(server.gpu or []))
        price = charge(hourly, seconds)
        if price <= 0:
            continue
        details = {"job_id": job.id, "attempt_id": attempt.id, "server_id": server.id, "seconds": seconds}
        add_entry(db, job.user_id, EntryKind.USAGE, -price, now, **details)
        add_entry(db, server.user_id, EntryKind.EARNING, earning(price, price_list), now, **details)
        written += 2
    return written
