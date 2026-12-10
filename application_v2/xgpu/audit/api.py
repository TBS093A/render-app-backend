"""Read-only Audit Trail query and NDJSON export API (G05).

Audit records are strictly append-only; no update or delete endpoints exist for any caller.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from xgpu.audit.models import AuditEvent
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.db import get_db
from xgpu.pagination import Page, PageParams, paginate
from xgpu.tenancy.service import can_manage_project

router = APIRouter(prefix="/audit", tags=["audit"])


class AuditEventSchema(BaseModel):
    id: int
    occurred_at: datetime
    actor_type: str
    actor_id: str
    project_id: int | None = None
    action: str
    resource_type: str
    resource_id: str
    request_id: str | None = None
    before: Any = None
    after: Any = None
    meta: dict[str, Any] | None = None

    model_config = {"from_attributes": True}


def _audit_query(
    db: Session,
    principal: Principal,
    *,
    project_id: int | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    resource_type: str | None = None,
    request_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
):
    query = db.query(AuditEvent)
    if project_id is not None:
        principal.require_project_scope(project_id)
        if not can_manage_project(db, principal, project_id):
            raise HTTPException(status_code=403, detail="Only project admins or owners may view project audit logs")
        query = query.filter(AuditEvent.project_id == project_id)
    elif principal.project_id is not None:
        if not can_manage_project(db, principal, principal.project_id):
            raise HTTPException(status_code=403, detail="Not enough permissions to read project audit logs")
        query = query.filter(AuditEvent.project_id == principal.project_id)
    elif not principal.is_admin:
        # Regular users without a project filter only see their own actor's audit trail
        query = query.filter(AuditEvent.actor_id == principal.actor_id)

    if action:
        query = query.filter(AuditEvent.action == action)
    if actor_id:
        query = query.filter(AuditEvent.actor_id == actor_id)
    if resource_type:
        query = query.filter(AuditEvent.resource_type == resource_type)
    if request_id:
        query = query.filter(AuditEvent.request_id == request_id)
    if since:
        query = query.filter(AuditEvent.occurred_at >= since)
    if until:
        query = query.filter(AuditEvent.occurred_at <= until)
    return query


@router.get("/events", response_model=Page[AuditEventSchema])
def list_audit_events(
    params: PageParams = Depends(),
    project_id: int | None = None,
    action: str | None = None,
    actor_id: str | None = None,
    resource_type: str | None = None,
    request_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    principal: Principal = Depends(require_principal("audit:read")),
    db: Session = Depends(get_db),
):
    query = _audit_query(
        db,
        principal,
        project_id=project_id,
        action=action,
        actor_id=actor_id,
        resource_type=resource_type,
        request_id=request_id,
        since=since,
        until=until,
    )
    return paginate(query, params, AuditEvent.id.desc(), AuditEventSchema.model_validate)


@router.get("/events/export")
def export_audit_events(
    project_id: int | None = None,
    action: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 1000,
    principal: Principal = Depends(require_principal("audit:read")),
    db: Session = Depends(get_db),
):
    """Export immutable audit events as NDJSON for external SIEM / compliance retention."""
    capped = max(1, min(limit, 5000))
    rows = (
        _audit_query(db, principal, project_id=project_id, action=action, since=since, until=until)
        .order_by(AuditEvent.id.asc())
        .limit(capped)
        .all()
    )
    lines = [json.dumps(AuditEventSchema.model_validate(r).model_dump(mode="json")) for r in rows]
    body = ("\n".join(lines) + "\n") if lines else ""
    return Response(content=body, media_type="application/x-ndjson")
