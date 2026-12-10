"""Credits: the user's balance and ledger, admin grants, the price list."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user, get_current_admin_user
from xgpu.billing import service
from xgpu.billing.models import CreditEntry, EntryKind
from xgpu.config import get_settings
from xgpu.db import get_db
from xgpu.identity.models import User
from xgpu.pagination import Page, PageParams, paginate

router = APIRouter(tags=["credits"])


class EntrySchema(BaseModel):
    id: int
    kind: EntryKind
    amount: Decimal
    job_id: str | None
    server_id: int | None
    seconds: float | None
    note: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class CreditsSchema(BaseModel):
    balance: Decimal
    billing: bool  # off: usage is metered but nothing is refused
    may_use_other_nodes: bool


class PricesSchema(BaseModel):
    credits_per_gpu_hour: Decimal  # per GPU of the node: a GPU task gets them all
    credits_per_cpu_hour: Decimal
    provider_share: Decimal  # of what others pay, to the node's owner


class GrantSchema(BaseModel):
    amount: Decimal = Field(description="Credits to add (negative: an adjustment down)")
    note: str | None = Field(default=None, max_length=500)


@router.get("/credits", response_model=CreditsSchema)
def my_credits(current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    balance = service.balance(db, current_user.id)
    return CreditsSchema(
        balance=balance,
        billing=get_settings().billing,
        may_use_other_nodes=service.may_use_other_nodes({current_user.id: balance}, current_user.id),
    )


@router.get("/credits/entries", response_model=Page[EntrySchema])
def my_entries(
    params: PageParams = Depends(),
    kind: EntryKind | None = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(CreditEntry).filter(CreditEntry.user_id == current_user.id)
    if kind:
        query = query.filter(CreditEntry.kind == kind)
    return paginate(query, params, CreditEntry.id.desc(), EntrySchema.model_validate)


@router.get("/credits/prices", response_model=PricesSchema)
def prices(current_user: User = Depends(get_current_active_user)):
    rates = service.rates()
    return PricesSchema(
        credits_per_gpu_hour=rates.gpu_hour, credits_per_cpu_hour=rates.cpu_hour, provider_share=rates.provider_share
    )


@router.post("/admin/users/{user_id}/credits", response_model=EntrySchema, status_code=201)
def grant(
    user_id: int,
    data: GrantSchema,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    if data.amount == 0:
        raise HTTPException(status_code=422, detail="amount must not be 0")
    if db.get(User, user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    from xgpu.audit.service import record_audit

    kind = EntryKind.GRANT if data.amount > 0 else EntryKind.ADJUSTMENT
    note = data.note or f"by {current_user.login}"
    entry = service.add_entry(db, user_id, kind, data.amount, datetime.utcnow(), note=note)
    db.flush()
    record_audit(
        db,
        actor=current_user,
        action="credits.adjusted",
        resource_type="credit_entry",
        resource_id=entry.id,
        after={"user_id": user_id, "kind": kind.value, "amount": str(data.amount), "note": note},
    )
    db.commit()
    db.refresh(entry)
    return EntrySchema.model_validate(entry)


# --- RateCards & AllocationUsage reconciliation (B01) --------------------------------------------


class RateCardCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    pool_id: int | None = None
    provider_user_id: int | None = None
    gpu_sku: str | None = Field(default=None, max_length=128)
    user_gpu_hour: Decimal = Field(ge=0)
    user_cpu_hour: Decimal = Field(default=Decimal("0"), ge=0)
    provider_gpu_hour: Decimal = Field(ge=0)
    provider_cpu_hour: Decimal = Field(default=Decimal("0"), ge=0)
    effective_from: datetime | None = None


class RateCardResponseSchema(BaseModel):
    id: int
    name: str
    version: int
    pool_id: int | None = None
    provider_user_id: int | None = None
    gpu_sku: str | None = None
    user_gpu_hour: Decimal
    user_cpu_hour: Decimal
    provider_gpu_hour: Decimal
    provider_cpu_hour: Decimal
    is_active: bool
    effective_from: datetime
    created_at: datetime

    model_config = {"from_attributes": True}


class AllocationUsageResponseSchema(BaseModel):
    id: int
    attempt_id: int
    job_id: str | None = None
    project_id: int | None = None
    server_id: int | None = None
    user_id: int
    provider_user_id: int | None = None
    price_snapshot_id: int | None = None
    period_start: datetime
    period_end: datetime
    seconds: float
    allocated_gpus: int
    allocated_cpu_cores: float
    allocated_ram_mb: int
    user_charge: Decimal
    provider_cost: Decimal
    platform_margin: Decimal
    created_at: datetime

    model_config = {"from_attributes": True}


@router.post("/admin/billing/rate-cards", response_model=RateCardResponseSchema, status_code=201)
def create_rate_card(
    data: RateCardCreateSchema,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    """Create a new versioned RateCard (auto-increments version for an existing card name, B01)."""
    from sqlalchemy import func

    from xgpu.audit.service import record_audit
    from xgpu.billing.models import RateCard

    now = datetime.utcnow()
    prev_version = db.query(func.max(RateCard.version)).filter(RateCard.name == data.name).scalar() or 0
    if prev_version > 0:
        db.query(RateCard).filter(RateCard.name == data.name, RateCard.is_active.is_(True)).update(
            {"is_active": False}, synchronize_session=False
        )
    card = RateCard(
        name=data.name,
        version=prev_version + 1,
        pool_id=data.pool_id,
        provider_user_id=data.provider_user_id,
        gpu_sku=data.gpu_sku,
        user_gpu_hour=data.user_gpu_hour,
        user_cpu_hour=data.user_cpu_hour,
        provider_gpu_hour=data.provider_gpu_hour,
        provider_cpu_hour=data.provider_cpu_hour,
        is_active=True,
        effective_from=data.effective_from or now,
        created_at=now,
    )
    db.add(card)
    db.flush()
    record_audit(
        db,
        actor=current_user,
        action="rate_card.created",
        resource_type="rate_card",
        resource_id=card.id,
        after={
            "name": card.name,
            "version": card.version,
            "gpu_sku": card.gpu_sku,
            "pool_id": card.pool_id,
            "user_gpu_hour": str(card.user_gpu_hour),
            "provider_gpu_hour": str(card.provider_gpu_hour),
        },
    )
    db.commit()
    db.refresh(card)
    return RateCardResponseSchema.model_validate(card)


@router.get("/billing/rate-cards", response_model=list[RateCardResponseSchema])
def list_rate_cards(
    active_only: bool = True,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    from xgpu.billing.models import RateCard

    query = db.query(RateCard)
    if active_only:
        query = query.filter(RateCard.is_active.is_(True))
    return [RateCardResponseSchema.model_validate(r) for r in query.order_by(RateCard.name, RateCard.version.desc()).all()]


@router.get("/billing/usage")
def list_allocation_usage(
    project_id: int | None = None,
    job_id: str | None = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Return allocation-based usage slices and reconciled user-charge vs provider-cost totals (B01)."""
    from xgpu.auth.principal import Principal
    from xgpu.billing.models import AllocationUsage
    from xgpu.tenancy.models import PrincipalKind
    from xgpu.tenancy.service import can_read_project

    query = db.query(AllocationUsage)
    if project_id is not None:
        principal = Principal(
            kind=PrincipalKind.USER,
            actor_id=f"user:{current_user.id}",
            scopes=frozenset({"*"}),
            user=current_user,
        )
        if not can_read_project(db, principal, project_id):
            raise HTTPException(status_code=403, detail="Not enough permissions for this project")
        query = query.filter(AllocationUsage.project_id == project_id)
    elif not current_user.is_admin:
        query = query.filter(
            (AllocationUsage.user_id == current_user.id) | (AllocationUsage.provider_user_id == current_user.id)
        )
    if job_id is not None:
        query = query.filter(AllocationUsage.job_id == job_id)
    rows = query.order_by(AllocationUsage.id.desc()).limit(500).all()
    total_user = sum((Decimal(r.user_charge) for r in rows), Decimal("0.0000"))
    total_provider = sum((Decimal(r.provider_cost) for r in rows), Decimal("0.0000"))
    total_margin = sum((Decimal(r.platform_margin) for r in rows), Decimal("0.0000"))
    return {
        "items": [AllocationUsageResponseSchema.model_validate(r).model_dump(mode="json") for r in rows],
        "summary": {
            "total_user_charge": str(total_user),
            "total_provider_cost": str(total_provider),
            "total_platform_margin": str(total_margin),
        },
    }


# --- Project Budgets & Pre-Submit Cost Estimation (B02) -----------------------------------------


class CostEstimateIn(BaseModel):
    gpu_count: int = Field(default=1, ge=0, le=128)
    cpu_cores: float = Field(default=4.0, ge=0.0, le=1024.0)
    estimated_hours: float = Field(default=1.0, gt=0.0, le=8760.0)
    pool_id: int | None = None
    gpu_sku: str | None = Field(default=None, max_length=128)


class ProjectBudgetIn(BaseModel):
    soft_limit: Decimal = Field(gt=0)
    hard_limit: Decimal | None = Field(default=None, gt=0)
    alert_thresholds_pct: list[int] = Field(default_factory=lambda: [50, 80, 100])
    exceeded_policy: str = Field(default="BLOCK_NEW_JOBS")


class BudgetReserveIn(BaseModel):
    amount: Decimal = Field(gt=0)


@router.post("/billing/estimate")
def api_estimate_job_cost(
    data: CostEstimateIn,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Pre-submit cost estimate range with explicit rate & utilization assumptions (B02)."""
    from xgpu.billing.budgets import estimate_job_cost

    return estimate_job_cost(
        db,
        gpu_count=data.gpu_count,
        cpu_cores=data.cpu_cores,
        estimated_hours=data.estimated_hours,
        pool_id=data.pool_id,
        gpu_sku=data.gpu_sku,
    ).to_dict()


@router.put("/projects/{project_id}/budget")
def api_upsert_project_budget(
    project_id: int,
    data: ProjectBudgetIn,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    from xgpu.auth.principal import Principal
    from xgpu.billing.budgets import upsert_project_budget
    from xgpu.billing.models import BudgetExceededPolicy
    from xgpu.tenancy.models import PrincipalKind
    from xgpu.tenancy.service import require_project_access

    principal = Principal(
        kind=PrincipalKind.USER,
        actor_id=f"user:{current_user.id}",
        scopes=frozenset({"*"}),
        user=current_user,
    )
    require_project_access(db, principal, project_id, write=True)
    try:
        policy = BudgetExceededPolicy(data.exceeded_policy)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid exceeded_policy: {data.exceeded_policy}") from exc

    budget = upsert_project_budget(
        db,
        project_id=project_id,
        soft_limit=data.soft_limit,
        hard_limit=data.hard_limit,
        alert_thresholds_pct=data.alert_thresholds_pct,
        exceeded_policy=policy,
        actor=("user", str(current_user.id)),
    )
    db.commit()
    return {
        "id": budget.id,
        "project_id": budget.project_id,
        "soft_limit": str(budget.soft_limit),
        "hard_limit": str(budget.hard_limit) if budget.hard_limit is not None else None,
        "alert_thresholds_pct": budget.alert_thresholds_pct,
        "exceeded_policy": budget.exceeded_policy.value,
        "reserved_amount": str(budget.reserved_amount),
    }


@router.post("/projects/{project_id}/budget/reserve")
def api_reserve_project_budget(
    project_id: int,
    data: BudgetReserveIn,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    from xgpu.auth.principal import Principal
    from xgpu.billing.budgets import reserve_budget
    from xgpu.tenancy.models import PrincipalKind
    from xgpu.tenancy.service import require_project_access

    principal = Principal(
        kind=PrincipalKind.USER,
        actor_id=f"user:{current_user.id}",
        scopes=frozenset({"*"}),
        user=current_user,
    )
    require_project_access(db, principal, project_id, write=True)
    budget = reserve_budget(db, project_id=project_id, amount=data.amount)
    db.commit()
    return {"project_id": project_id, "reserved_amount": str(budget.reserved_amount) if budget else "0.0000"}


@router.post("/projects/{project_id}/budget/evaluate")
def api_evaluate_project_budget(
    project_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    from xgpu.auth.principal import Principal
    from xgpu.billing.budgets import evaluate_project_budget
    from xgpu.tenancy.models import PrincipalKind
    from xgpu.tenancy.service import require_project_access

    principal = Principal(
        kind=PrincipalKind.USER,
        actor_id=f"user:{current_user.id}",
        scopes=frozenset({"*"}),
        user=current_user,
    )
    require_project_access(db, principal, project_id, write=True)
    res = evaluate_project_budget(db, project_id=project_id)
    db.commit()
    return res
