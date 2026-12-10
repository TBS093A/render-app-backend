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
