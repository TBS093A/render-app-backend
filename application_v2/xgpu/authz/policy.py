"""Authorization rules in one place.

Every owned object that can be shared with groups (3D models, AI models, renders, datasets,
servers, jobs) is described by a ``SharedResource``; ``visible``, ``can_read``, ``can_edit`` and
``can_remove`` apply the same rules to all of them:

- admins see and manage everything,
- owners see, edit and remove their own objects,
- public objects (``public_column``) are readable by everybody,
- group members read objects linked to groups whose read flag allows their role
  (``readable_group_ids``), and remove them when the group's remove flag allows it
  (``check_object_remove_permissions``).

The ``check_*`` group functions keep the semantics of the previous main.py: a member with role
PRO_USER acts as a group moderator.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Query, Session

from xgpu.catalog.models import AiModel, Dataset, ThreeDModel, ThreeDRender
from xgpu.compute.models import Server
from xgpu.endpoints.models import InferenceEndpoint
from xgpu.groups.models import (
    Group,
    GroupAiModel,
    GroupDataset,
    GroupJob,
    GroupMember,
    GroupRender,
    GroupServer,
    GroupThreeDModel,
)
from xgpu.identity.models import User, UserRole
from xgpu.jobs.models import Job
from xgpu.pipelines.models import Pipeline
from xgpu.sweeps.models import Sweep


@dataclass(frozen=True)
class SharedResource:
    """An owned model (``user_id``), shared with groups through a link table when it has one."""

    name: str
    model: type
    link: type | None = None
    link_column: str | None = None
    public_column: str | None = None

    @property
    def link_fk(self):
        return getattr(self.link, self.link_column)


THREE_D_MODELS = SharedResource("3D model", ThreeDModel, GroupThreeDModel, "model_id")
AI_MODELS = SharedResource("AI model", AiModel, GroupAiModel, "model_id", public_column="is_public")
RENDERS = SharedResource("Render", ThreeDRender, GroupRender, "render_id")
DATASETS = SharedResource("Dataset", Dataset, GroupDataset, "dataset_id", public_column="is_public")
SERVERS = SharedResource("Server", Server, GroupServer, "server_id")
JOBS = SharedResource("Job", Job, GroupJob, "job_id")
PIPELINES = SharedResource("Pipeline", Pipeline)  # owner (and admins) only
SWEEPS = SharedResource("Sweep", Sweep)  # owner (and admins) only
ENDPOINTS = SharedResource("Inference endpoint", InferenceEndpoint)  # owner (and admins) only


# --- group rules (semantics of the previous monolith) -------------------------------------------


def _group_and_member(db: Session, group_id: int, user_id: int) -> tuple[Group | None, GroupMember | None]:
    group = db.get(Group, group_id)
    if not group:
        return None, None
    member = db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id).first()
    return group, member


def check_group_permissions(db: Session, group_id: int, user_id: int, required_role: UserRole | None = None) -> bool:
    group, member = _group_and_member(db, group_id, user_id)
    if not group:
        return False
    if group.admin_id == user_id:
        return True
    if not member:
        return False
    return member.role == required_role if required_role else True


def check_object_permissions(
    db: Session, group_id: int, user_id: int, object_user_id: int, is_write: bool = False
) -> bool:
    group, member = _group_and_member(db, group_id, user_id)
    if not group:
        return False
    if group.admin_id == user_id:
        return True
    if not member:
        return False
    if object_user_id == user_id or not is_write:
        return True
    if member.role == UserRole.USER:
        return bool(group.user_write_allowed)
    if member.role == UserRole.PRO_USER:
        return bool(group.moderator_write_allowed)
    return True


def check_object_remove_permissions(db: Session, group_id: int, user_id: int, object_user_id: int) -> bool:
    group, member = _group_and_member(db, group_id, user_id)
    if not group:
        return False
    if group.admin_id == user_id or object_user_id == user_id:
        return True
    if not member:
        return False
    if member.role == UserRole.USER:
        return bool(group.user_remove_allowed)
    if member.role == UserRole.PRO_USER:
        return bool(group.moderator_remove_allowed)
    return False


def readable_group_ids(db: Session, user_id: int) -> set[int]:
    """Groups whose objects the user may read: groups they administer, plus memberships whose
    role is allowed to read (USER -> user_read_allowed, PRO_USER -> moderator_read_allowed)."""
    ids = {row[0] for row in db.query(Group.id).filter(Group.admin_id == user_id).all()}
    for member in db.query(GroupMember).filter(GroupMember.user_id == user_id).all():
        group = member.group
        if member.role == UserRole.USER:
            allowed = group.user_read_allowed
        elif member.role == UserRole.PRO_USER:
            allowed = group.moderator_read_allowed
        else:
            allowed = True
        if allowed:
            ids.add(group.id)
    return ids


# --- shared resources ---------------------------------------------------------------------------


def visible(db: Session, user: User, resource: SharedResource) -> Query:
    """Query of every object of ``resource`` the user may read."""
    query = db.query(resource.model)
    if user.is_admin:
        return query
    conditions = [resource.model.user_id == user.id]
    if resource.public_column:
        conditions.append(getattr(resource.model, resource.public_column).is_(True))
    group_ids = readable_group_ids(db, user.id) if resource.link else set()
    if group_ids:
        shared_ids = select(resource.link_fk).where(resource.link.group_id.in_(group_ids))
        conditions.append(resource.model.id.in_(shared_ids))
    return query.filter(or_(*conditions))


def can_read(db: Session, user: User, obj, resource: SharedResource) -> bool:
    if user.is_admin or obj.user_id == user.id:
        return True
    return visible(db, user, resource).filter(resource.model.id == obj.id).first() is not None


def can_edit(user: User, obj) -> bool:
    return user.is_admin or obj.user_id == user.id


def can_remove(db: Session, user: User, obj, resource: SharedResource) -> bool:
    if can_edit(user, obj):
        return True
    if resource.link is None:
        return False
    links = db.query(resource.link).filter(resource.link_fk == obj.id).all()
    return any(check_object_remove_permissions(db, link.group_id, user.id, obj.user_id) for link in links)


# --- scheduling ---------------------------------------------------------------------------------


def usable_server_ids_via_groups(db: Session, user_id: int) -> set[int]:
    group_ids = readable_group_ids(db, user_id)
    if not group_ids:
        return set()
    rows = db.query(GroupServer.server_id).filter(GroupServer.group_id.in_(group_ids)).all()
    return {row[0] for row in rows}


def can_use_server(user_id: int, server: Server, group_server_ids: set[int]) -> bool:
    """A job owned by ``user_id`` may run on: own servers, shared servers, servers of its groups."""
    return server.user_id == user_id or bool(server.is_shared) or server.id in group_server_ids
