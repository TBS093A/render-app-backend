"""Project-scoped Secrets REST API: create, list metadata, rotate, revoke (G04).

Plaintext secret values are write-only on this user-facing API and are NEVER echoed in responses,
job parameters, errors or audit logs. Only an authorized active attempt on its assigned server
may resolve secret values at runtime via ``POST /agent/v1/attempts/{attempt_id}/secrets``.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.db import get_db
from xgpu.secrets.models import SecretKind, SecretRef
from xgpu.secrets.store import SecretStore
from xgpu.tenancy.service import can_manage_project, can_read_project

router = APIRouter(prefix="/projects/{project_id}/secrets", tags=["secrets"])


class SecretCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    value: str = Field(min_length=1, max_length=65_536)
    kind: SecretKind = SecretKind.GENERIC
    description: str | None = Field(default=None, max_length=500)


class SecretRotateSchema(BaseModel):
    value: str = Field(min_length=1, max_length=65_536)


class SecretRefResponseSchema(BaseModel):
    id: int
    project_id: int
    name: str
    kind: SecretKind
    description: str | None = None
    current_version: int
    created_by_actor: str | None = None
    created_at: datetime
    updated_at: datetime
    revoked_at: datetime | None = None

    model_config = {"from_attributes": True}


def _store(request: Request) -> SecretStore:
    return request.app.state.secret_store


def _require_secret_manager(db: Session, principal: Principal, project_id: int) -> None:
    principal.require_project_scope(project_id)
    if not can_manage_project(db, principal, project_id):
        raise HTTPException(status_code=403, detail="Not enough permissions to manage project secrets")


@router.post("", response_model=SecretRefResponseSchema, status_code=201)
def create_secret(
    project_id: int,
    data: SecretCreateSchema,
    request: Request,
    principal: Principal = Depends(require_principal("secrets:manage")),
    db: Session = Depends(get_db),
):
    _require_secret_manager(db, principal, project_id)
    store = _store(request)
    try:
        ref = store.create(
            db,
            project_id=project_id,
            name=data.name,
            value=data.value,
            kind=data.kind,
            description=data.description,
            actor=principal.actor_id,
        )
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"Secret '{data.name}' already exists in this project")
    record_audit(
        db,
        actor=principal,
        action="secret.created",
        resource_type="secret",
        resource_id=ref.id,
        project_id=project_id,
        after={"name": ref.name, "kind": ref.kind.value, "version": ref.current_version},
        secret_values=(data.value,),
    )
    db.commit()
    db.refresh(ref)
    return SecretRefResponseSchema.model_validate(ref)


@router.get("", response_model=list[SecretRefResponseSchema])
def list_secrets(
    project_id: int,
    principal: Principal = Depends(require_principal("secrets:read")),
    db: Session = Depends(get_db),
):
    principal.require_project_scope(project_id)
    if not can_read_project(db, principal, project_id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    rows = (
        db.query(SecretRef)
        .filter(SecretRef.project_id == project_id, SecretRef.revoked_at.is_(None))
        .order_by(SecretRef.id)
        .all()
    )
    return [SecretRefResponseSchema.model_validate(r) for r in rows]


@router.post("/{secret_id}/rotate", response_model=SecretRefResponseSchema)
def rotate_secret(
    project_id: int,
    secret_id: int,
    data: SecretRotateSchema,
    request: Request,
    principal: Principal = Depends(require_principal("secrets:manage")),
    db: Session = Depends(get_db),
):
    _require_secret_manager(db, principal, project_id)
    ref = (
        db.query(SecretRef)
        .filter(SecretRef.id == secret_id, SecretRef.project_id == project_id, SecretRef.revoked_at.is_(None))
        .first()
    )
    if ref is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    previous_version = ref.current_version
    _store(request).rotate(db, ref, new_value=data.value, actor=principal.actor_id)
    record_audit(
        db,
        actor=principal,
        action="secret.rotated",
        resource_type="secret",
        resource_id=ref.id,
        project_id=project_id,
        before={"name": ref.name, "version": previous_version},
        after={"name": ref.name, "version": ref.current_version},
        secret_values=(data.value,),
    )
    db.commit()
    db.refresh(ref)
    return SecretRefResponseSchema.model_validate(ref)


@router.delete("/{secret_id}")
def delete_secret(
    project_id: int,
    secret_id: int,
    request: Request,
    principal: Principal = Depends(require_principal("secrets:manage")),
    db: Session = Depends(get_db),
):
    _require_secret_manager(db, principal, project_id)
    ref = (
        db.query(SecretRef)
        .filter(SecretRef.id == secret_id, SecretRef.project_id == project_id, SecretRef.revoked_at.is_(None))
        .first()
    )
    if ref is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    _store(request).revoke(db, ref)
    record_audit(
        db,
        actor=principal,
        action="secret.revoked",
        resource_type="secret",
        resource_id=ref.id,
        project_id=project_id,
        before={"name": ref.name, "version": ref.current_version},
    )
    db.commit()
    return {"message": "Secret revoked"}
