"""Authorization rules in one place (personal, legacy ACLGroup, and multi-tenant Project scope).

Every owned object that can be shared with groups or scoped to a Project (3D models, AI models,
renders, datasets, servers, jobs, pipelines, sweeps, endpoints) is described by ``SharedResource``;
``visible``, ``can_read``, ``can_edit`` and ``can_remove`` apply the same rules to all of them:

1. **Project-scoped objects (``project_id IS NOT NULL``, G01)**:
   - Strict tenant isolation: a non-admin caller may ONLY read/see them if they hold active
     membership in that exact ``project_id`` (or are a ServiceAccount pinned to that project).
   - Membership removal immediately cuts off visibility across HTTP, WS and presigned URLs.
   - ``VIEWER`` members are strictly read-only; ``MEMBER`` may edit/remove their own objects;
     ``ADMIN``/``OWNER`` may edit/remove any object in the project.
   - Project-pinned credentials (PAT or ServiceAccount) can NEVER see resources outside their
     ``principal.project_id``.
2. **Personal objects (``project_id IS NULL``)**:
   - Backward-compatible with existing owner/admin/public/ACLGroup rules.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Query, Session

from xgpu.auth.principal import Principal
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
from xgpu.tenancy.models import PrincipalKind
from xgpu.tenancy.service import project_member, readable_project_ids


@dataclass(frozen=True)
class SharedResource:
    """An owned model (``user_id``), optionally scoped to a Project and/or shared with groups."""

    name: str
    model: type
    link: type | None = None
    link_column: str | None = None
    public_column: str | None = None
    project_column: str | None = "project_id"

    @property
    def link_fk(self):
        return getattr(self.link, self.link_column)

    @property
    def project_col(self):
        if self.project_column and hasattr(self.model, self.project_column):
            return getattr(self.model, self.project_column)
        return None


THREE_D_MODELS = SharedResource("3D model", ThreeDModel, GroupThreeDModel, "model_id")
AI_MODELS = SharedResource("AI model", AiModel, GroupAiModel, "model_id", public_column="is_public")
RENDERS = SharedResource("Render", ThreeDRender, GroupRender, "render_id")
DATASETS = SharedResource("Dataset", Dataset, GroupDataset, "dataset_id", public_column="is_public")
SERVERS = SharedResource("Server", Server, GroupServer, "server_id")
JOBS = SharedResource("Job", Job, GroupJob, "job_id")
PIPELINES = SharedResource("Pipeline", Pipeline)  # project members / owner / admins
SWEEPS = SharedResource("Sweep", Sweep)  # project members / owner / admins
ENDPOINTS = SharedResource("Inference endpoint", InferenceEndpoint)  # project members / owner / admins


def _as_principal(actor: User | Principal) -> Principal:
    if isinstance(actor, Principal):
        return actor
    return Principal(
        kind=PrincipalKind.USER,
        actor_id=f"user:{actor.id}",
        scopes=frozenset({"*"}),
        user=actor,
    )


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


# --- shared & project-scoped resources ----------------------------------------------------------


def visible(
    db: Session,
    actor: User | Principal,
    resource: SharedResource,
    *,
    project_id: int | None = None,
) -> Query:
    """Query of every object of ``resource`` the caller may read (with strict tenant isolation)."""
    principal = _as_principal(actor)
    query = db.query(resource.model)
    project_col = resource.project_col

    # Project-pinned credential (ServiceAccount or project-scoped PAT)
    if principal.project_id is not None:
        if project_col is None:
            return query.filter(False)
        if project_id is not None and project_id != principal.project_id:
            return query.filter(False)
        return query.filter(project_col == principal.project_id)

    if principal.is_service_account:
        return query.filter(False)

    user = principal.user
    assert user is not None
    if principal.is_admin:
        if project_id is not None and project_col is not None:
            return query.filter(project_col == project_id)
        return query

    user_projects = readable_project_ids(db, user)
    if project_id is not None:
        if project_col is None or project_id not in user_projects:
            return query.filter(False)
        return query.filter(project_col == project_id)

    # Personal / non-project resources (project_id IS NULL)
    personal_conditions = [resource.model.user_id == user.id]
    if resource.public_column:
        personal_conditions.append(getattr(resource.model, resource.public_column).is_(True))
    group_ids = readable_group_ids(db, user.id) if resource.link else set()
    if group_ids:
        shared_ids = select(resource.link_fk).where(resource.link.group_id.in_(group_ids))
        personal_conditions.append(resource.model.id.in_(shared_ids))

    if project_col is None:
        return query.filter(or_(*personal_conditions))

    unscoped = and_(project_col.is_(None), or_(*personal_conditions))
    if user_projects:
        return query.filter(or_(unscoped, project_col.in_(user_projects)))
    return query.filter(unscoped)


def can_read(db: Session, actor: User | Principal, obj, resource: SharedResource) -> bool:
    principal = _as_principal(actor)
    obj_project_id = getattr(obj, "project_id", None)

    if principal.project_id is not None:
        return obj_project_id == principal.project_id
    if principal.is_service_account:
        return False
    if principal.is_admin:
        return True

    user = principal.user
    assert user is not None
    if obj_project_id is not None:
        return project_member(db, obj_project_id, user.id) is not None
    if obj.user_id == user.id:
        return True
    return visible(db, principal, resource).filter(resource.model.id == obj.id).first() is not None


def can_edit(actor: User | Principal, obj, db: Session | None = None) -> bool:
    principal = _as_principal(actor)
    obj_project_id = getattr(obj, "project_id", None)

    if principal.project_id is not None:
        return obj_project_id == principal.project_id
    if principal.is_service_account:
        return False
    if principal.is_admin:
        return True

    user = principal.user
    assert user is not None
    if obj_project_id is not None:
        if db is None:
            return False
        member = project_member(db, obj_project_id, user.id)
        if member is None or not member.role.can_write:
            return False
        return member.role.can_manage or obj.user_id == user.id
    return obj.user_id == user.id


def can_remove(db: Session, actor: User | Principal, obj, resource: SharedResource) -> bool:
    principal = _as_principal(actor)
    obj_project_id = getattr(obj, "project_id", None)

    if obj_project_id is not None:
        return can_edit(principal, obj, db=db)

    if can_edit(principal, obj, db=db):
        return True
    if resource.link is None or principal.user is None:
        return False
    links = db.query(resource.link).filter(resource.link_fk == obj.id).all()
    return any(check_object_remove_permissions(db, link.group_id, principal.user.id, obj.user_id) for link in links)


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
