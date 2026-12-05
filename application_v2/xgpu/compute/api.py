"""Server (compute node) management for users (moved from main.py).

The agent-facing part (self update, heartbeat) lives in xgpu.agent.api.
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.policy import check_group_read_permissions, check_object_remove_permissions
from xgpu.compute.models import Server, ServerStatus, ServerType, generate_server_token
from xgpu.compute.schemas import ServerCreateSchema, ServerListResponseSchema, ServerResponseSchema, ServerUpdateSchema
from xgpu.db import get_db
from xgpu.groups.models import GroupMember, GroupServer
from xgpu.identity.models import User

router = APIRouter(tags=["servers"])


def _present(server: Server, user: User) -> ServerResponseSchema:
    data = ServerResponseSchema.model_validate(server)
    if not (user.is_admin or server.user_id == user.id):
        data.token = None
    return data


@router.post("/servers", response_model=ServerResponseSchema)
def create_server(
    server: ServerCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if server.type == ServerType.AI and not server.worker_type:
        raise HTTPException(status_code=400, detail="Worker type must be specified for AI servers")
    db_server = Server(
        user_id=current_user.id,
        name=server.name,
        type=server.type,
        worker_type=server.worker_type,
        description=server.description,
        is_shared=server.is_shared,
        tasks_limit=server.tasks_limit,
        token=generate_server_token(),
        status=ServerStatus.OFFLINE,
        ram="0",
        site="default",
    )
    db.add(db_server)
    db.commit()
    db.refresh(db_server)
    return _present(db_server, current_user)


@router.put("/servers/{server_id}", response_model=ServerResponseSchema)
def update_server(
    server_id: int,
    server: ServerUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(Server).filter(Server.id == server_id)
    if not current_user.is_admin:
        query = query.filter(Server.user_id == current_user.id)
    db_server = query.first()
    if not db_server:
        raise HTTPException(status_code=404, detail="Server not found or not authorized")
    update_data = server.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    if len(update_data) > 1:
        raise HTTPException(status_code=400, detail="Only one field can be updated at a time")
    for field, value in update_data.items():
        setattr(db_server, field, value)
    db.commit()
    db.refresh(db_server)
    return _present(db_server, current_user)


@router.delete("/servers/{server_id}")
def delete_server(server_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    db_server = db.query(Server).filter(Server.id == server_id).first()
    if not db_server:
        raise HTTPException(status_code=404, detail="Server not found or not authorized")
    if not (current_user.is_admin or db_server.user_id == current_user.id):
        group_servers = db.query(GroupServer).filter(GroupServer.server_id == server_id).all()
        if not any(
            check_object_remove_permissions(db, gs.group_id, current_user.id, db_server.user_id) for gs in group_servers
        ):
            raise HTTPException(status_code=404, detail="Server not found or not authorized")
    db.delete(db_server)
    db.commit()
    return {"message": "Server deleted successfully"}


@router.get("/servers", response_model=ServerListResponseSchema)
def get_servers(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if current_user.is_admin:
        query = db.query(Server)
    else:
        query = db.query(Server).filter(Server.user_id == current_user.id)
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_server_ids = [
                row[0]
                for row in db.query(GroupServer.server_id)
                .join(GroupMember, GroupMember.group_id == GroupServer.group_id)
                .filter(GroupMember.user_id == current_user.id)
                .all()
            ]
            if group_server_ids:
                query = query.union(db.query(Server).filter(Server.id.in_(group_server_ids)))
    total_count = query.count()
    servers = query.order_by(Server.id).offset((page - 1) * limit).limit(limit).all()
    return ServerListResponseSchema(
        page=page, limit=limit, total_count=total_count, items=[_present(s, current_user) for s in servers]
    )


@router.get("/servers/{server_id}", response_model=ServerResponseSchema)
def get_server(server_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    if not (current_user.is_admin or server.user_id == current_user.id):
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            has_group_access = (
                db.query(GroupServer)
                .join(GroupMember, GroupMember.group_id == GroupServer.group_id)
                .filter(GroupServer.server_id == server_id, GroupMember.user_id == current_user.id)
                .first()
                is not None
            )
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    return _present(server, current_user)
