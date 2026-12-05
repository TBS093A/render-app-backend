"""Groups: membership and sharing of 3D models, AI models, servers, renders and jobs.

Group administration (update, delete, members) belongs to the group admin and platform admins.
Sharing an object with a group, or unsharing it, needs group membership plus write permission
for the object (``check_object_permissions``); the routes for every shareable resource are
generated from one implementation (``_link_routes``).
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import FORBIDDEN, load
from xgpu.authz.policy import (
    AI_MODELS,
    DATASETS,
    JOBS,
    RENDERS,
    SERVERS,
    THREE_D_MODELS,
    SharedResource,
    check_group_permissions,
    check_object_permissions,
)
from xgpu.db import get_db
from xgpu.groups.models import Group, GroupMember
from xgpu.groups.schemas import (
    GroupCreateSchema,
    GroupMemberAddSchema,
    GroupMemberUpdateSchema,
    GroupResponseSchema,
    GroupUpdateSchema,
)
from xgpu.identity.models import User
from xgpu.pagination import Page, PageParams, paginate

router = APIRouter(tags=["groups"])


def _group(db: Session, group_id: int) -> Group:
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return group


def _administered_group(db: Session, user: User, group_id: int) -> Group:
    group = _group(db, group_id)
    if not (user.is_admin or group.admin_id == user.id):
        raise HTTPException(status_code=403, detail="Only the group admin can do this")
    return group


def _member(db: Session, group_id: int, user_id: int) -> GroupMember:
    member = db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id).first()
    if member is None:
        raise HTTPException(status_code=404, detail="Member not found in this group")
    return member


def _ensure_unique_name(db: Session, name: str, group_id: int | None = None) -> None:
    query = db.query(Group).filter(Group.name == name)
    if group_id is not None:
        query = query.filter(Group.id != group_id)
    if query.first():
        raise HTTPException(status_code=400, detail="Group with this name already exists")


# --- groups -------------------------------------------------------------------------------------


@router.post("/groups", response_model=GroupResponseSchema)
def create_group(
    data: GroupCreateSchema, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)
):
    _ensure_unique_name(db, data.name)
    group = Group(admin_id=current_user.id, **data.model_dump())
    db.add(group)
    db.commit()
    db.refresh(group)
    return group


@router.get("/groups", response_model=Page[GroupResponseSchema])
def get_groups(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = db.query(Group)
    if not current_user.is_admin:
        # outer join: a freshly created group has no members yet but must be visible to its admin
        query = (
            query.outerjoin(GroupMember, GroupMember.group_id == Group.id)
            .filter(or_(Group.admin_id == current_user.id, GroupMember.user_id == current_user.id))
            .distinct()
        )
    return paginate(query, params, Group.id)


@router.get("/groups/{group_id}", response_model=GroupResponseSchema)
def get_group(group_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    group = _group(db, group_id)
    if not (current_user.is_admin or check_group_permissions(db, group_id, current_user.id)):
        raise HTTPException(status_code=403, detail=FORBIDDEN)
    return group


@router.put("/groups/{group_id}", response_model=GroupResponseSchema)
def update_group(
    group_id: int,
    data: GroupUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    group = _administered_group(db, current_user, group_id)
    changes = data.model_dump(exclude_none=True)
    if "name" in changes:
        _ensure_unique_name(db, changes["name"], group_id)
    for field, value in changes.items():
        setattr(group, field, value)
    db.commit()
    db.refresh(group)
    return group


@router.delete("/groups/{group_id}")
def delete_group(group_id: int, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    db.delete(_administered_group(db, current_user, group_id))
    db.commit()
    return {"message": "Group deleted successfully"}


# --- members ------------------------------------------------------------------------------------


@router.post("/groups/{group_id}/members", response_model=GroupResponseSchema)
def add_group_member(
    group_id: int,
    data: GroupMemberAddSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    group = _administered_group(db, current_user, group_id)
    if db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == data.user_id).first():
        raise HTTPException(status_code=400, detail="User is already a member of this group")
    if db.get(User, data.user_id) is None:
        raise HTTPException(status_code=404, detail="User not found")
    db.add(GroupMember(group_id=group_id, user_id=data.user_id, role=data.role))
    db.commit()
    db.refresh(group)
    return group


@router.put("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def update_group_member(
    group_id: int,
    user_id: int,
    data: GroupMemberUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    group = _administered_group(db, current_user, group_id)
    member = _member(db, group_id, user_id)
    if data.role is not None:
        member.role = data.role
    db.commit()
    db.refresh(group)
    return group


@router.delete("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def remove_group_member(
    group_id: int,
    user_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    group = _administered_group(db, current_user, group_id)
    db.delete(_member(db, group_id, user_id))
    db.commit()
    db.refresh(group)
    return group


# --- sharing objects with groups ----------------------------------------------------------------


def _shareable(db: Session, user: User, group_id: int, resource: SharedResource, object_id):
    """The object, once the user may change what ``group_id`` shares of it."""
    _group(db, group_id)
    obj = load(db, resource, object_id)
    allowed = user.is_admin or (
        check_group_permissions(db, group_id, user.id)
        and check_object_permissions(db, group_id, user.id, obj.user_id, is_write=True)
    )
    if not allowed:
        raise HTTPException(status_code=403, detail=FORBIDDEN)
    return obj


def _link_routes(segment: str, slug: str, resource: SharedResource, id_type: type) -> None:
    def find_link(db: Session, group_id: int, object_id):
        return (
            db.query(resource.link)
            .filter(resource.link.group_id == group_id, resource.link_fk == object_id)
            .first()
        )

    def add(
        group_id: int,
        object_id: id_type,
        current_user: User = Depends(get_current_active_user),
        db: Session = Depends(get_db),
    ):
        _shareable(db, current_user, group_id, resource, object_id)
        if find_link(db, group_id, object_id):
            raise HTTPException(status_code=400, detail=f"{resource.name} is already in this group")
        db.add(resource.link(group_id=group_id, **{resource.link_column: object_id}))
        db.commit()
        return {"message": f"{resource.name} added to group successfully"}

    def remove(
        group_id: int,
        object_id: id_type,
        current_user: User = Depends(get_current_active_user),
        db: Session = Depends(get_db),
    ):
        _shareable(db, current_user, group_id, resource, object_id)
        link = find_link(db, group_id, object_id)
        if link is None:
            raise HTTPException(status_code=404, detail=f"{resource.name} is not in this group")
        db.delete(link)
        db.commit()
        return {"message": f"{resource.name} removed from group successfully"}

    path = f"/groups/{{group_id}}/{segment}/{{object_id}}"
    router.add_api_route(path, add, methods=["POST"], name=f"add_{slug}_to_group")
    router.add_api_route(path, remove, methods=["DELETE"], name=f"remove_{slug}_from_group")


_link_routes("3d-models", "3d_model", THREE_D_MODELS, int)
_link_routes("ai-models", "ai_model", AI_MODELS, int)
_link_routes("servers", "server", SERVERS, int)
_link_routes("renders", "render", RENDERS, int)
_link_routes("datasets", "dataset", DATASETS, int)
_link_routes("jobs", "job", JOBS, str)
