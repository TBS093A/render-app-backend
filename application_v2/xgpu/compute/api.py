"""Server (compute node) management for users.

The agent-facing part (self update, heartbeat) lives in xgpu.agent.api. The agent token is shown
only in the responses that issue it (creation, rotation) and is stored as a hash.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import load_editable, load_readable, load_removable
from xgpu.authz.policy import SERVERS, visible
from xgpu.compute.models import Server, ServerStatus, ServerType
from xgpu.compute.schemas import (
    ServerCreateSchema,
    ServerResponseSchema,
    ServerUpdateSchema,
    ServerWithTokenSchema,
)
from xgpu.db import get_db
from xgpu.identity.models import User
from xgpu.pagination import Page, PageParams, paginate

router = APIRouter(tags=["servers"])


def _with_token(server: Server, token: str) -> ServerWithTokenSchema:
    return ServerWithTokenSchema(**ServerResponseSchema.model_validate(server).model_dump(), token=token)


@router.post("/servers", response_model=ServerWithTokenSchema)
def create_server(
    data: ServerCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if data.type == ServerType.AI and not data.worker_type:
        raise HTTPException(status_code=400, detail="Worker type must be specified for AI servers")
    server = Server(user_id=current_user.id, status=ServerStatus.OFFLINE, ram="0", site="default", **data.model_dump())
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
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=400, detail="No fields to update")
    server = load_editable(db, current_user, SERVERS, server_id)
    for field, value in changes.items():
        setattr(server, field, value)
    db.commit()
    return ServerResponseSchema.model_validate(server)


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
    return paginate(visible(db, current_user, SERVERS), params, Server.id, ServerResponseSchema.model_validate)


@router.get("/servers/{server_id}", response_model=ServerResponseSchema)
def get_server(server_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    return ServerResponseSchema.model_validate(load_readable(db, current_user, SERVERS, server_id))
