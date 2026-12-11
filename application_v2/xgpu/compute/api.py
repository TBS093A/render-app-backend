"""Server (compute node) management for users.

The agent-facing part (self update, heartbeat) lives in xgpu.agent.api. The agent token is shown
only in the responses that issue it (creation, rotation) and is stored as a hash.
"""

from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import load_editable, load_readable, load_removable
from xgpu.authz.policy import SERVERS, visible
from xgpu.compute.lifecycle import LifecycleTransitionError, NodeLifecycleState, validate_lifecycle_transition
from xgpu.compute.models import ComputePool, Server, ServerStatus, ServerType
from xgpu.compute.pools import can_manage_pool
from xgpu.compute.runtime_state import fetch_active_workloads_by_server
from xgpu.compute.schemas import (
    NodeDrainRequestSchema,
    NodeLifecycleReasonSchema,
    NodeQuarantineRequestSchema,
    NodeUnquarantineRequestSchema,
    ServerCreateSchema,
    ServerResponseSchema,
    ServerUpdateSchema,
    ServerWithTokenSchema,
)
from xgpu.db import get_db
from xgpu.events.outbox import emit, server_topic
from xgpu.identity.models import User
from xgpu.jobs import service as job_service
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.jobs.models import Attempt
from xgpu.pagination import Page, PageParams, paginate

router = APIRouter(tags=["servers"])


def _serialize_servers(db: Session, servers: list[Server]) -> list[ServerResponseSchema]:
    workloads_by_server = fetch_active_workloads_by_server(db, [s.id for s in servers])
    result: list[ServerResponseSchema] = []
    for server in servers:
        payload = ServerResponseSchema.model_validate(server).model_dump()
        payload["active_workloads"] = workloads_by_server.get(server.id, [])
        result.append(ServerResponseSchema(**payload))
    return result


def _serialize_server(db: Session, server: Server) -> ServerResponseSchema:
    return _serialize_servers(db, [server])[0]


def _with_token(server: Server, token: str) -> ServerWithTokenSchema:
    return ServerWithTokenSchema(**ServerResponseSchema.model_validate(server).model_dump(), token=token)


def _validate_pool_assignment(db: Session, user: User, pool_id: int | None) -> None:
    if pool_id is None:
        return
    pool = db.get(ComputePool, pool_id)
    if pool is None:
        raise HTTPException(status_code=404, detail="Compute pool not found")
    if not can_manage_pool(user, pool):
        raise HTTPException(status_code=403, detail="Not enough permissions to assign servers to this pool")


def _drain_active_attempts(db: Session, server: Server, now: datetime, reason: str, grace_seconds: int) -> int:
    """Request graceful checkpoint preemption on every active attempt running on ``server``."""
    active = (
        db.query(Attempt)
        .filter(Attempt.server_id == server.id, Attempt.status.in_(list(ATTEMPT_ACTIVE)))
        .order_by(Attempt.id)
        .with_for_update()
        .all()
    )
    remaining = 0
    for attempt in active:
        outcome = job_service.request_graceful_preemption(
            db, attempt, now, reason, grace_seconds=grace_seconds
        )
        if outcome in ("checkpoint_requested", "already_requested"):
            remaining += 1
    return remaining


def _apply_lifecycle_transition(
    db: Session,
    server: Server,
    user: User,
    target: NodeLifecycleState,
    *,
    action: str,
    reason: str | None,
    now: datetime,
    allow_unquarantine: bool = False,
    drain_deadline_at: datetime | None = None,
) -> None:
    previous = server.lifecycle_state or NodeLifecycleState.SCHEDULABLE
    try:
        validate_lifecycle_transition(previous, target, allow_unquarantine=allow_unquarantine)
    except LifecycleTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    server.lifecycle_state = target
    server.lifecycle_reason = reason
    server.lifecycle_updated_at = now
    server.drain_deadline_at = drain_deadline_at
    emit(
        db,
        server_topic(server.id),
        "server.lifecycle_changed",
        server_id=server.id,
        previous_state=previous.value,
        lifecycle_state=target.value,
        reason=reason,
    )
    record_audit(
        db,
        actor=("user", str(user.id)),
        action=f"server.lifecycle.{action}",
        resource_type="server",
        resource_id=server.id,
        project_id=server.project_id,
        before={"lifecycle_state": previous.value},
        after={"lifecycle_state": target.value, "reason": reason},
        now=now,
    )


@router.post("/servers", response_model=ServerWithTokenSchema)
def create_server(
    data: ServerCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if data.type == ServerType.AI and not data.worker_type:
        raise HTTPException(status_code=400, detail="Worker type must be specified for AI servers")
    _validate_pool_assignment(db, current_user, data.pool_id)
    payload = data.model_dump(mode="json")
    server = Server(user_id=current_user.id, status=ServerStatus.OFFLINE, ram="0", site="default", **payload)
    token = server.issue_token()
    db.add(server)
    db.commit()
    db.refresh(server)
    return _with_token(server, token)


@router.post("/servers/{server_id}/token", response_model=ServerWithTokenSchema)
def rotate_server_token(
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Issue a new agent token; the previous one stops working immediately."""
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    token = server.issue_token()
    db.commit()
    return _with_token(server, token)


@router.put("/servers/{server_id}", response_model=ServerResponseSchema)
def update_server(
    server_id: int,
    data: ServerUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    changes = data.model_dump(exclude_unset=True, mode="json")
    if not changes:
        raise HTTPException(status_code=400, detail="No fields to update")
    server = load_editable(db, current_user, SERVERS, server_id)
    if "pool_id" in changes:
        _validate_pool_assignment(db, current_user, changes["pool_id"])
    for field, value in changes.items():
        setattr(server, field, value)
    db.commit()
    db.refresh(server)
    return _serialize_server(db, server)


@router.delete("/servers/{server_id}")
def delete_server(
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    db.delete(load_removable(db, current_user, SERVERS, server_id))
    db.commit()
    return {"message": "Server deleted successfully"}


@router.get("/servers", response_model=Page[ServerResponseSchema])
def get_servers(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return paginate(
        visible(db, current_user, SERVERS),
        params,
        Server.id,
        present_batch=lambda items: _serialize_servers(db, items),
    )


@router.get("/servers/{server_id}", response_model=ServerResponseSchema)
def get_server(server_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    return _serialize_server(db, load_readable(db, current_user, SERVERS, server_id))


# --- Node Lifecycle Operations (S05) ------------------------------------------------------------


@router.post("/servers/{server_id}/cordon", response_model=ServerResponseSchema)
def cordon_server(
    server_id: int,
    data: NodeLifecycleReasonSchema = NodeLifecycleReasonSchema(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Block new task placements on this node while allowing running tasks to finish (S05)."""
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        NodeLifecycleState.CORDONED,
        action="cordon",
        reason=data.reason or "cordoned by operator",
        now=datetime.utcnow(),
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)


@router.post("/servers/{server_id}/uncordon", response_model=ServerResponseSchema)
def uncordon_server(
    server_id: int,
    data: NodeLifecycleReasonSchema = NodeLifecycleReasonSchema(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Return a cordoned/maintenance/draining node to SCHEDULABLE; refuses QUARANTINED nodes (S05)."""
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        NodeLifecycleState.SCHEDULABLE,
        action="uncordon",
        reason=data.reason,
        now=datetime.utcnow(),
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)


@router.post("/servers/{server_id}/drain", response_model=ServerResponseSchema)
def drain_server(
    server_id: int,
    data: NodeDrainRequestSchema = NodeDrainRequestSchema(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Cordon node and gracefully checkpoint/evict active attempts within ``grace_seconds`` (S05 + T04)."""
    now = datetime.utcnow()
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    reason = data.reason or "node drain"
    remaining = _drain_active_attempts(db, server, now, f"node draining: {reason}", data.grace_seconds)
    target = NodeLifecycleState.DRAINING if remaining > 0 else NodeLifecycleState.MAINTENANCE
    deadline = now + timedelta(seconds=data.grace_seconds) if remaining > 0 else None
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        target,
        action="drain",
        reason=reason,
        now=now,
        drain_deadline_at=deadline,
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)


@router.post("/servers/{server_id}/maintenance", response_model=ServerResponseSchema)
def enter_maintenance(
    server_id: int,
    data: NodeLifecycleReasonSchema = NodeLifecycleReasonSchema(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Mark a node in MAINTENANCE state (non-schedulable, S05)."""
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        NodeLifecycleState.MAINTENANCE,
        action="maintenance",
        reason=data.reason or "scheduled maintenance",
        now=datetime.utcnow(),
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)


@router.post("/servers/{server_id}/quarantine", response_model=ServerResponseSchema)
def quarantine_server(
    server_id: int,
    data: NodeQuarantineRequestSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Isolate an unhealthy node into QUARANTINED state; requires explicit manual unquarantine (S05)."""
    now = datetime.utcnow()
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    if data.drain_active:
        _drain_active_attempts(db, server, now, f"node quarantined: {data.reason}", data.grace_seconds)
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        NodeLifecycleState.QUARANTINED,
        action="quarantine",
        reason=data.reason,
        now=now,
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)


@router.post("/servers/{server_id}/unquarantine", response_model=ServerResponseSchema)
def unquarantine_server(
    server_id: int,
    data: NodeUnquarantineRequestSchema = NodeUnquarantineRequestSchema(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Explicit manual operator unquarantine: moves QUARANTINED -> CORDONED (or SCHEDULABLE if requested, S05)."""
    server = load_editable(db, current_user, SERVERS, server_id, for_update=True)
    if server.lifecycle_state != NodeLifecycleState.QUARANTINED:
        raise HTTPException(status_code=409, detail=f"Node is not QUARANTINED (current: {server.lifecycle_state.value})")
    target = NodeLifecycleState.SCHEDULABLE if data.schedulable else NodeLifecycleState.CORDONED
    _apply_lifecycle_transition(
        db,
        server,
        current_user,
        target,
        action="unquarantine",
        reason=data.reason or "unquarantined by operator",
        now=datetime.utcnow(),
        allow_unquarantine=True,
    )
    db.commit()
    db.refresh(server)
    return ServerResponseSchema.model_validate(server)
