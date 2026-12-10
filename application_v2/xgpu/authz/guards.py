"""HTTP-facing helpers: load an object and enforce the policy, or raise 404/403."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.auth.principal import Principal
from xgpu.authz.policy import SharedResource, can_edit, can_read, can_remove
from xgpu.identity.models import User

FORBIDDEN = "Not enough permissions"


def load(db: Session, resource: SharedResource, obj_id, *, for_update: bool = False):
    query = db.query(resource.model).filter(resource.model.id == obj_id)
    if for_update:
        query = query.with_for_update()
    obj = query.first()
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{resource.name} not found")
    return obj


def _ensure(allowed: bool) -> None:
    if not allowed:
        raise HTTPException(status_code=403, detail=FORBIDDEN)


def load_readable(db: Session, actor: User | Principal, resource: SharedResource, obj_id):
    obj = load(db, resource, obj_id)
    _ensure(can_read(db, actor, obj, resource))
    return obj


def load_editable(db: Session, actor: User | Principal, resource: SharedResource, obj_id, *, for_update: bool = False):
    obj = load(db, resource, obj_id, for_update=for_update)
    _ensure(can_edit(actor, obj, db=db))
    return obj


def load_removable(db: Session, actor: User | Principal, resource: SharedResource, obj_id):
    obj = load(db, resource, obj_id)
    _ensure(can_remove(db, actor, obj, resource))
    return obj
