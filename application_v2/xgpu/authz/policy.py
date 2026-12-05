"""Authorization rules in one place.

The ``check_*`` functions are moved unchanged from the previous main.py (group permissions,
where a member with role PRO_USER acts as a group moderator). New code should go through the
``can_*`` helpers below instead of re-implementing owner/admin/group checks in endpoints.
"""

from sqlalchemy.orm import Session

from xgpu.catalog.models import ThreeDModel
from xgpu.compute.models import Server
from xgpu.groups.models import Group, GroupMember, GroupServer, GroupThreeDModel
from xgpu.identity.models import User, UserRole


def check_group_permissions(db: Session, group_id: int, user_id: int, required_role: UserRole | None = None) -> bool:
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    if group.admin_id == user_id:
        return True
    member = db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id).first()
    if not member:
        return False
    if required_role:
        return member.role == required_role
    return True


def check_object_permissions(
    db: Session, group_id: int, user_id: int, object_user_id: int, is_write: bool = False
) -> bool:
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    if group.admin_id == user_id:
        return True
    member = db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id).first()
    if not member:
        return False
    if object_user_id == user_id:
        return True
    if is_write:
        if member.role == UserRole.USER:
            return group.user_write_allowed
        elif member.role == UserRole.PRO_USER:
            return group.moderator_write_allowed
    return True


def check_object_remove_permissions(db: Session, group_id: int, user_id: int, object_user_id: int) -> bool:
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    if group.admin_id == user_id:
        return True
    if object_user_id == user_id:
        return True
    member = db.query(GroupMember).filter(GroupMember.group_id == group_id, GroupMember.user_id == user_id).first()
    if not member:
        return False
    if member.role == UserRole.USER:
        return group.user_remove_allowed
    elif member.role == UserRole.PRO_USER:
        return group.moderator_remove_allowed
    return False


def check_group_read_permissions(db: Session, user_id: int, user_role: UserRole) -> bool:
    """Whether the user may read objects shared through any of their groups."""
    if user_role in (UserRole.ADMIN, UserRole.SUPER_ADMIN):
        return True
    for group_member in db.query(GroupMember).filter(GroupMember.user_id == user_id).all():
        group = group_member.group
        if group_member.role == UserRole.USER and group.user_read_allowed:
            return True
        elif group_member.role == UserRole.PRO_USER and group.moderator_read_allowed:
            return True
    return False


# --- helpers used by jobs / scheduling ---------------------------------------------------------


def readable_group_ids(db: Session, user_id: int) -> set[int]:
    """Groups whose objects the user may read: groups they administer, plus memberships whose
    role is allowed to read (USER -> user_read_allowed, PRO_USER -> moderator_read_allowed)."""
    ids = {row[0] for row in db.query(Group.id).filter(Group.admin_id == user_id).all()}
    for member in db.query(GroupMember).filter(GroupMember.user_id == user_id).all():
        group = member.group
        if member.role == UserRole.USER and group.user_read_allowed:
            ids.add(group.id)
        elif member.role == UserRole.PRO_USER and group.moderator_read_allowed:
            ids.add(group.id)
        elif member.role not in (UserRole.USER, UserRole.PRO_USER):
            ids.add(group.id)
    return ids


def can_read_three_d_model(db: Session, user: User, model: ThreeDModel) -> bool:
    if user.is_admin or model.user_id == user.id:
        return True
    group_ids = readable_group_ids(db, user.id)
    if not group_ids:
        return False
    shared = (
        db.query(GroupThreeDModel)
        .filter(GroupThreeDModel.model_id == model.id, GroupThreeDModel.group_id.in_(group_ids))
        .first()
    )
    return shared is not None


def usable_server_ids_via_groups(db: Session, user_id: int) -> set[int]:
    group_ids = readable_group_ids(db, user_id)
    if not group_ids:
        return set()
    rows = db.query(GroupServer.server_id).filter(GroupServer.group_id.in_(group_ids)).all()
    return {row[0] for row in rows}


def can_use_server(user_id: int, server: Server, group_server_ids: set[int]) -> bool:
    """A job owned by ``user_id`` may run on: own servers, shared servers, servers of its groups."""
    return server.user_id == user_id or bool(server.is_shared) or server.id in group_server_ids
