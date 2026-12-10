"""ComputePool CRUD and independent access-policy management API (S03)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.compute.models import ComputePool, ComputePoolAccess
from xgpu.compute.pools import can_manage_pool, can_use_pool
from xgpu.compute.schemas import (
    ComputePoolAccessCreateSchema,
    ComputePoolAccessSchema,
    ComputePoolCreateSchema,
    ComputePoolResponseSchema,
    ComputePoolUpdateSchema,
)
from xgpu.db import get_db
from xgpu.identity.models import User

router = APIRouter(prefix="/pools", tags=["pools"])


def _load_pool(db: Session, pool_id: int) -> ComputePool:
    pool = db.get(ComputePool, pool_id)
    if pool is None:
        raise HTTPException(status_code=404, detail="Compute pool not found")
    return pool


def _load_managed_pool(db: Session, user: User, pool_id: int) -> ComputePool:
    pool = _load_pool(db, pool_id)
    if not can_manage_pool(user, pool):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return pool


@router.post("", response_model=ComputePoolResponseSchema, status_code=201)
def create_pool(
    data: ComputePoolCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = ComputePool(
        owner_id=current_user.id,
        name=data.name,
        description=data.description,
        workload_kind=data.workload_kind,
        region=data.region,
        labels=dict(data.labels),
        taints=[t.model_dump(mode="json") for t in data.taints],
        access_policy=data.access_policy,
    )
    db.add(pool)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Compute pool '{data.name}' already exists")
    db.refresh(pool)
    return ComputePoolResponseSchema.model_validate(pool)


@router.get("", response_model=list[ComputePoolResponseSchema])
def list_pools(
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pools = db.query(ComputePool).order_by(ComputePool.id).all()
    return [
        ComputePoolResponseSchema.model_validate(pool)
        for pool in pools
        if can_manage_pool(current_user, pool) or can_use_pool(pool, current_user)
    ]


@router.get("/{pool_id}", response_model=ComputePoolResponseSchema)
def get_pool(
    pool_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = _load_pool(db, pool_id)
    if not (can_manage_pool(current_user, pool) or can_use_pool(pool, current_user)):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return ComputePoolResponseSchema.model_validate(pool)


@router.put("/{pool_id}", response_model=ComputePoolResponseSchema)
def update_pool(
    pool_id: int,
    data: ComputePoolUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = _load_managed_pool(db, current_user, pool_id)
    changes = data.model_dump(exclude_unset=True, mode="json")
    if not changes:
        raise HTTPException(status_code=400, detail="No fields to update")
    for field, value in changes.items():
        setattr(pool, field, value)
    db.commit()
    db.refresh(pool)
    return ComputePoolResponseSchema.model_validate(pool)


@router.delete("/{pool_id}")
def delete_pool(
    pool_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = _load_managed_pool(db, current_user, pool_id)
    db.delete(pool)
    db.commit()
    return {"message": "Compute pool deleted successfully"}


@router.get("/{pool_id}/access", response_model=list[ComputePoolAccessSchema])
def list_pool_access(
    pool_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = _load_managed_pool(db, current_user, pool_id)
    return [ComputePoolAccessSchema.model_validate(r) for r in pool.access_rules]


@router.post("/{pool_id}/access", response_model=ComputePoolAccessSchema, status_code=201)
def grant_pool_access(
    pool_id: int,
    data: ComputePoolAccessCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    pool = _load_managed_pool(db, current_user, pool_id)
    if (data.user_id is None) == (data.role is None):
        raise HTTPException(status_code=422, detail="Specify exactly one of user_id or role")
    if data.user_id is not None and db.get(User, data.user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    rule = ComputePoolAccess(
        pool_id=pool.id,
        user_id=data.user_id,
        role=data.role,
        allow_submit=data.allow_submit,
    )
    db.add(rule)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Access rule already exists for this principal")
    db.refresh(rule)
    return ComputePoolAccessSchema.model_validate(rule)


@router.delete("/{pool_id}/access/{access_id}")
def revoke_pool_access(
    pool_id: int,
    access_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    _load_managed_pool(db, current_user, pool_id)
    rule = (
        db.query(ComputePoolAccess)
        .filter(ComputePoolAccess.id == access_id, ComputePoolAccess.pool_id == pool_id)
        .first()
    )
    if rule is None:
        raise HTTPException(status_code=404, detail="Pool access rule not found")
    db.delete(rule)
    db.commit()
    return {"message": "Pool access rule removed"}
