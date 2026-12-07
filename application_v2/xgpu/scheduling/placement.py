"""Choosing servers for a task group: filter -> score, all-or-nothing for gangs.

Pure functions over plain data, so the policy is unit-testable without a database.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from xgpu.workloads.base import Requirements


@dataclass
class Candidate:
    server_id: int
    owner_id: int
    site: str
    is_shared: bool
    capabilities: frozenset[str]
    free_slots: int
    active: int
    gpu_memory_mb: int
    in_user_groups: bool = False
    reputation: float = 0.5  # share of passed result checks (xgpu.verification)
    address: str | None = None  # reachable by the other nodes of its site (needed by gangs)


@dataclass(frozen=True)
class Constraints:
    """Per-group limits on top of the workload's requirements (result verification): nodes and
    owners that must not take the group, and the record a node of another user needs."""

    exclude_servers: frozenset[int] = frozenset()
    exclude_owners: frozenset[int] = frozenset()
    min_reputation: float = 0.0
    own_nodes_only: bool = False  # the user is out of credits: only their own nodes take it


NO_CONSTRAINTS = Constraints()


def eligible(
    candidate: Candidate, *, user_id: int, workload: str, req: Requirements, limits: Constraints = NO_CONSTRAINTS
) -> bool:
    if candidate.free_slots <= 0:
        return False
    if workload not in candidate.capabilities:
        return False
    if not (candidate.owner_id == user_id or candidate.is_shared or candidate.in_user_groups):
        return False
    if limits.own_nodes_only and candidate.owner_id != user_id:
        return False
    if candidate.server_id in limits.exclude_servers or candidate.owner_id in limits.exclude_owners:
        return False
    if candidate.owner_id != user_id and candidate.reputation < limits.min_reputation:
        return False
    if req.gpu and candidate.gpu_memory_mb <= 0:
        return False
    if req.min_gpu_memory_mb and candidate.gpu_memory_mb < req.min_gpu_memory_mb:
        return False
    return True


def score(candidate: Candidate, *, user_id: int) -> float:
    value = 0.0
    if candidate.owner_id == user_id:
        value += 100.0  # prefer the user's own hardware
    else:
        value += 20.0 * candidate.reputation  # then nodes with a better record
    value -= 10.0 * candidate.active  # spread load
    value += candidate.gpu_memory_mb / 1024.0  # then the bigger GPU
    return value


def place_group(
    candidates: list[Candidate],
    *,
    size: int,
    user_id: int,
    workload: str,
    req: Requirements,
    limits: Constraints = NO_CONSTRAINTS,
) -> list[Candidate] | None:
    """Pick ``size`` distinct servers, or None when the whole group cannot start now.

    For size > 1 (gangs, e.g. multi-node DDP) all servers must share one site and announce an
    ``address`` the others reach them at, because the processes need direct, low-latency
    connectivity to each other.
    """
    pool = [c for c in candidates if eligible(c, user_id=user_id, workload=workload, req=req, limits=limits)]
    pool.sort(key=lambda c: (-score(c, user_id=user_id), c.server_id))
    if size <= 1:
        return pool[:1] or None

    pool = [c for c in pool if c.address]
    by_site: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in pool:
        by_site[candidate.site].append(candidate)
    best: list[Candidate] | None = None
    best_score = float("-inf")
    for site in sorted(by_site):
        members = by_site[site]
        if len(members) < size:
            continue
        chosen = members[:size]
        total = sum(score(c, user_id=user_id) for c in chosen)
        if total > best_score:
            best, best_score = chosen, total
    return best
