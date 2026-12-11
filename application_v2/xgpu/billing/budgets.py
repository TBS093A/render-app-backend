"""Project Budgets, Pre-Submit Cost Estimation, Reservations & Exceeded Policy (Stage E4: B02).

Design invariants:
- Soft limit emits deduplicated threshold alerts (unique on ``(budget_id, period_start, threshold_pct)``)
  and NEVER stops running jobs.
- Hard limit enforces predictable configured policy:
  - ``NOTIFY_ONLY``: alerts only
  - ``BLOCK_NEW_JOBS``: rejects new submissions/reservations (HTTP 402)
  - ``CHECKPOINT_AND_STOP``: rejects new submissions AND requests graceful checkpoint stop (T04)
    on active ``RUNNING`` attempts of that project.
- Pre-submit cost estimation returns an explicit ``[min_cost, expected_cost, max_cost]`` range with
  clear rate & utilization assumptions for UI display.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.billing import service as billing_service
from xgpu.billing.models import (
    AllocationUsage,
    BudgetAlert,
    BudgetExceededPolicy,
    ProjectBudget,
    RateCard,
)
from xgpu.events.outbox import emit, job_topic
from xgpu.jobs.domain import AttemptStatus
from xgpu.jobs.models import Attempt, Job, Task

BUDGET_TOPIC = "billing.budgets"


@dataclass(frozen=True)
class CostEstimateRange:
    min_cost: Decimal
    expected_cost: Decimal
    max_cost: Decimal
    rate_gpu_hour: Decimal
    rate_cpu_hour: Decimal
    rate_card_name: str | None
    rate_card_version: int
    assumptions: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_cost": str(self.min_cost),
            "expected_cost": str(self.expected_cost),
            "max_cost": str(self.max_cost),
            "rate_gpu_hour": str(self.rate_gpu_hour),
            "rate_cpu_hour": str(self.rate_cpu_hour),
            "rate_card_name": self.rate_card_name,
            "rate_card_version": self.rate_card_version,
            "assumptions": list(self.assumptions),
        }


def estimate_job_cost(
    db: Session,
    *,
    gpu_count: int = 1,
    cpu_cores: float = 4.0,
    estimated_hours: float = 1.0,
    pool_id: int | None = None,
    gpu_sku: str | None = None,
) -> CostEstimateRange:
    """Compute a pre-submit cost range with explicit assumptions using active RateCard or defaults (B02)."""
    card = None
    q = db.query(RateCard).filter(RateCard.is_active.is_(True))
    if pool_id is not None and gpu_sku:
        card = q.filter(RateCard.pool_id == pool_id, RateCard.gpu_sku == gpu_sku).order_by(RateCard.version.desc()).first()
    if card is None and gpu_sku:
        card = q.filter(RateCard.gpu_sku == gpu_sku).order_by(RateCard.version.desc()).first()
    if card is None and pool_id is not None:
        card = q.filter(RateCard.pool_id == pool_id).order_by(RateCard.version.desc()).first()

    if card is not None:
        gpu_rate = Decimal(card.user_gpu_hour)
        cpu_rate = Decimal(card.user_cpu_hour)
        card_name = card.name
        card_version = card.version
    else:
        defaults = billing_service.rates()
        gpu_rate = defaults.gpu_hour
        cpu_rate = defaults.cpu_hour
        card_name = None
        card_version = 0

    hours = Decimal(str(max(0.01, estimated_hours)))
    hourly = (Decimal(max(0, gpu_count)) * gpu_rate) + (Decimal(str(max(0.0, cpu_cores))) * cpu_rate)
    expected = (hourly * hours).quantize(Decimal("0.0001"))
    min_cost = (expected * Decimal("0.80")).quantize(Decimal("0.0001"))
    max_cost = (expected * Decimal("1.50")).quantize(Decimal("0.0001"))

    assumptions = (
        f"Rate source: {f'{card_name} v{card_version}' if card_name else 'platform default rates'}",
        f"Resources: {gpu_count} GPU(s) @ {gpu_rate}/hr + {cpu_cores} CPU core(s) @ {cpu_rate}/hr",
        f"Duration estimate: {estimated_hours:.2f}h (range reflects -20% early convergence to +50% retry/preemption overhead)",
        "Final charge is computed strictly from metered AllocationUsage slices and PriceSnapshot",
    )
    return CostEstimateRange(
        min_cost=min_cost,
        expected_cost=expected,
        max_cost=max_cost,
        rate_gpu_hour=gpu_rate,
        rate_cpu_hour=cpu_rate,
        rate_card_name=card_name,
        rate_card_version=card_version,
        assumptions=assumptions,
    )


def upsert_project_budget(
    db: Session,
    *,
    project_id: int,
    soft_limit: Decimal,
    hard_limit: Decimal | None = None,
    alert_thresholds_pct: list[int] | None = None,
    exceeded_policy: BudgetExceededPolicy = BudgetExceededPolicy.BLOCK_NEW_JOBS,
    actor: tuple[str, str] = ("user", "0"),
    now: datetime | None = None,
) -> ProjectBudget:
    now = now or datetime.utcnow()
    if soft_limit <= 0:
        raise HTTPException(status_code=422, detail="soft_limit must be positive")
    if hard_limit is not None and hard_limit < soft_limit:
        raise HTTPException(status_code=422, detail="hard_limit must be >= soft_limit")
    thresholds = sorted({int(t) for t in (alert_thresholds_pct or [50, 80, 100]) if 1 <= int(t) <= 200})

    budget = db.query(ProjectBudget).filter(ProjectBudget.project_id == project_id).first()
    if budget is None:
        budget = ProjectBudget(
            project_id=project_id,
            soft_limit=soft_limit,
            hard_limit=hard_limit,
            alert_thresholds_pct=thresholds,
            exceeded_policy=exceeded_policy,
            reserved_amount=Decimal("0.0000"),
            period_start=now,
            created_at=now,
            updated_at=now,
        )
        db.add(budget)
    else:
        budget.soft_limit = soft_limit
        budget.hard_limit = hard_limit
        budget.alert_thresholds_pct = thresholds
        budget.exceeded_policy = exceeded_policy
        budget.updated_at = now
    db.flush()

    record_audit(
        db,
        actor=actor,
        action="project.budget.updated",
        resource_type="project_budget",
        resource_id=budget.id,
        project_id=project_id,
        after={
            "soft_limit": str(soft_limit),
            "hard_limit": str(hard_limit) if hard_limit is not None else None,
            "alert_thresholds_pct": thresholds,
            "exceeded_policy": exceeded_policy.value,
        },
        now=now,
    )
    return budget


def project_period_spend(db: Session, budget: ProjectBudget) -> Decimal:
    total = (
        db.query(func.coalesce(func.sum(AllocationUsage.user_charge), 0))
        .filter(
            AllocationUsage.project_id == budget.project_id,
            AllocationUsage.created_at >= budget.period_start,
        )
        .scalar()
    )
    return Decimal(total or 0).quantize(Decimal("0.0001"))


def reserve_budget(db: Session, *, project_id: int, amount: Decimal) -> ProjectBudget | None:
    """Atomically reserve estimated funds under row lock before job submit; raises HTTP 402 if hard_limit exceeded."""
    budget = (
        db.query(ProjectBudget)
        .filter(ProjectBudget.project_id == project_id)
        .with_for_update()
        .first()
    )
    if budget is None:
        return None
    spent = project_period_spend(db, budget)
    projected = spent + Decimal(budget.reserved_amount or 0) + Decimal(amount)
    if (
        budget.hard_limit is not None
        and budget.exceeded_policy in (BudgetExceededPolicy.BLOCK_NEW_JOBS, BudgetExceededPolicy.CHECKPOINT_AND_STOP)
        and projected > Decimal(budget.hard_limit)
    ):
        raise HTTPException(
            status_code=402,
            detail=(
                f"Project {project_id} hard budget limit ({budget.hard_limit}) exceeded "
                f"(spent={spent}, reserved={budget.reserved_amount}, requested={amount})"
            ),
        )
    budget.reserved_amount = (Decimal(budget.reserved_amount or 0) + Decimal(amount)).quantize(Decimal("0.0001"))
    db.flush()
    return budget


def release_budget_reservation(db: Session, *, project_id: int | None, amount: Decimal) -> None:
    """Release a job's reserved budget amount atomically when the job reaches a terminal state."""
    if project_id is None or Decimal(amount or 0) <= 0:
        return
    budget = (
        db.query(ProjectBudget)
        .filter(ProjectBudget.project_id == project_id)
        .with_for_update()
        .first()
    )
    if budget is None:
        return
    remaining = max(Decimal("0.0000"), Decimal(budget.reserved_amount or 0) - Decimal(amount))
    budget.reserved_amount = remaining.quantize(Decimal("0.0001"))
    db.flush()


def evaluate_active_project_budgets(db: Session, now: datetime) -> int:
    """Evaluate all configured project budgets during scheduler reconciliation (soft alerts + hard policy)."""
    budgets = db.query(ProjectBudget).order_by(ProjectBudget.id).with_for_update(skip_locked=True).all()
    evaluated = 0
    for budget in budgets:
        evaluate_project_budget(db, project_id=budget.project_id, now=now)
        evaluated += 1
    return evaluated


def evaluate_project_budget(
    db: Session,
    *,
    project_id: int,
    checkpoint_grace_seconds: int = 120,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate spend against soft/hard thresholds, emit deduplicated alerts, and apply exceeded_policy (B02)."""
    now = now or datetime.utcnow()
    budget = db.query(ProjectBudget).filter(ProjectBudget.project_id == project_id).first()
    if budget is None:
        raise HTTPException(status_code=404, detail="Project budget not configured")

    spent = project_period_spend(db, budget)
    committed = (spent + Decimal(budget.reserved_amount or 0)).quantize(Decimal("0.0001"))
    soft = Decimal(budget.soft_limit)
    hard = Decimal(budget.hard_limit) if budget.hard_limit is not None else None

    pct_of_soft = float((committed / soft) * Decimal(100)) if soft > 0 else 0.0
    existing_thresholds = {
        row[0]
        for row in db.query(BudgetAlert.threshold_pct)
        .filter(BudgetAlert.budget_id == budget.id, BudgetAlert.period_start == budget.period_start)
        .all()
    }

    newly_fired: list[int] = []
    for threshold in sorted(budget.alert_thresholds_pct or []):
        if pct_of_soft >= threshold and threshold not in existing_thresholds:
            alert = BudgetAlert(
                budget_id=budget.id,
                project_id=project_id,
                period_start=budget.period_start,
                threshold_pct=threshold,
                spent_amount=committed,
                limit_amount=soft,
                fired_at=now,
            )
            db.add(alert)
            newly_fired.append(threshold)
            emit(
                db,
                BUDGET_TOPIC,
                "budget.threshold_reached",
                project_id=project_id,
                budget_id=budget.id,
                threshold_pct=threshold,
                spent_amount=str(committed),
                soft_limit=str(soft),
                hard_limit=str(hard) if hard is not None else None,
            )

    soft_exceeded = committed >= soft
    hard_exceeded = hard is not None and committed >= hard
    checkpointed_attempts: list[int] = []

    # Soft limit NEVER stops running jobs; hard limit enforces configured exceeded_policy
    if hard_exceeded and budget.exceeded_policy == BudgetExceededPolicy.CHECKPOINT_AND_STOP:
        running = (
            db.query(Attempt)
            .join(Task, Task.id == Attempt.task_id)
            .join(Job, Job.id == Task.job_id)
            .filter(
                Job.project_id == project_id,
                Attempt.status == AttemptStatus.RUNNING,
            )
            .all()
        )
        for attempt in running:
            attempt.status = AttemptStatus.CHECKPOINT_REQUESTED
            attempt.checkpoint_requested_at = now
            attempt.checkpoint_deadline_at = now + timedelta(seconds=checkpoint_grace_seconds)
            attempt.error = f"Project {project_id} hard budget limit ({hard}) exceeded; graceful checkpoint stop requested"
            checkpointed_attempts.append(attempt.id)
            emit(
                db,
                job_topic(attempt.task.job_id),
                "attempt.checkpoint_requested",
                attempt_id=attempt.id,
                reason="project_hard_budget_exceeded",
                deadline_at=attempt.checkpoint_deadline_at.isoformat(),
            )

    db.flush()
    all_alerts = (
        db.query(BudgetAlert)
        .filter(BudgetAlert.budget_id == budget.id, BudgetAlert.period_start == budget.period_start)
        .order_by(BudgetAlert.threshold_pct)
        .all()
    )
    return {
        "project_id": project_id,
        "spent_amount": str(spent),
        "reserved_amount": str(budget.reserved_amount),
        "committed_amount": str(committed),
        "soft_limit": str(soft),
        "hard_limit": str(hard) if hard is not None else None,
        "exceeded_policy": budget.exceeded_policy.value,
        "soft_exceeded": soft_exceeded,
        "hard_exceeded": hard_exceeded,
        "newly_fired_thresholds": newly_fired,
        "fired_thresholds": [a.threshold_pct for a in all_alerts],
        "checkpointed_attempts": checkpointed_attempts,
    }
