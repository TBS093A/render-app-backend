"""Immutable audit write path with automatic secret redaction and request_id correlation (G05)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from xgpu.audit.context import get_request_id
from xgpu.audit.models import AuditEvent
from xgpu.auth.principal import Principal
from xgpu.identity.models import User
from xgpu.secrets.masking import sanitize_payload


def _actor_fields(actor: Principal | User | tuple[str, str] | None) -> tuple[str, str]:
    if isinstance(actor, Principal):
        return actor.kind.value, actor.actor_id
    if isinstance(actor, User):
        return "user", f"user:{actor.id}"
    if isinstance(actor, tuple) and len(actor) == 2:
        return str(actor[0]), str(actor[1])
    return "system", "system"


def record_audit(
    db: Session,
    *,
    actor: Principal | User | tuple[str, str] | None,
    action: str,
    resource_type: str,
    resource_id: Any,
    project_id: int | None = None,
    before: Any = None,
    after: Any = None,
    meta: dict[str, Any] | None = None,
    secret_values: Iterable[str] = (),
    now: datetime | None = None,
) -> AuditEvent:
    """Append an immutable, sanitized AuditEvent inside the caller's transaction."""
    actor_type, actor_id = _actor_fields(actor)
    event = AuditEvent(
        occurred_at=now or datetime.utcnow(),
        actor_type=actor_type,
        actor_id=actor_id,
        project_id=project_id,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id),
        request_id=get_request_id(),
        before=sanitize_payload(before, secret_values=secret_values),
        after=sanitize_payload(after, secret_values=secret_values),
        meta=sanitize_payload(meta, secret_values=secret_values),
    )
    db.add(event)
    return event
