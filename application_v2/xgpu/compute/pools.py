"""ComputePool access evaluation (independent of legacy ACLGroup, S03)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from xgpu.compute.models import ComputePool, ComputePoolAccess
from xgpu.identity.models import User
from xgpu.scheduling.selectors import PoolAccessPolicy


def can_manage_pool(user: User, pool: ComputePool) -> bool:
    """Admins and the pool owner can manage pool configuration and access rules."""
    return bool(user.is_admin or (pool.owner_id is not None and pool.owner_id == user.id))


def can_use_pool(pool: ComputePool, user: User, access_rules: list[ComputePoolAccess] | None = None) -> bool:
    """Whether ``user`` is allowed to schedule jobs onto ``pool``."""
    if pool.access_policy == PoolAccessPolicy.OPEN:
        return True
    if user.is_admin or (pool.owner_id is not None and pool.owner_id == user.id):
        return True
    rules = access_rules if access_rules is not None else list(pool.access_rules or [])
    for rule in rules:
        if not rule.allow_submit:
            continue
        if rule.user_id is not None and rule.user_id == user.id:
            return True
        if rule.role is not None and rule.role == user.role:
            return True
    return False


def allowed_pool_ids_for_users(
    db: Session,
    pools_by_id: dict[int, ComputePool],
    users_by_id: dict[int, User],
) -> dict[int, set[int]]:
    """Batch-compute allowed ComputePool IDs for a set of users in one query."""
    if not pools_by_id or not users_by_id:
        return {uid: set() for uid in users_by_id}
    rules = db.query(ComputePoolAccess).filter(ComputePoolAccess.pool_id.in_(list(pools_by_id))).all()
    rules_by_pool: dict[int, list[ComputePoolAccess]] = {pid: [] for pid in pools_by_id}
    for rule in rules:
        rules_by_pool[rule.pool_id].append(rule)

    allowed: dict[int, set[int]] = {}
    for uid, user in users_by_id.items():
        allowed[uid] = {
            pid
            for pid, pool in pools_by_id.items()
            if can_use_pool(pool, user, rules_by_pool.get(pid, []))
        }
    return allowed
