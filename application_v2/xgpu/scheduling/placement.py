"""Choosing servers for a task group: filter -> score, all-or-nothing for gangs.

Pure functions over plain data, so the policy is unit-testable without a database.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from xgpu.scheduling.resources import GPUDevice, ResourceCapacity, ResourceRequest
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
    capacity: ResourceCapacity | None = None

    def __post_init__(self) -> None:
        if self.capacity is None:
            gpus = (
                (GPUDevice(uuid=f"gpu-{self.server_id}-0", index=0, name="GPU", memory_mb=self.gpu_memory_mb),)
                if self.gpu_memory_mb > 0
                else ()
            )
            self.capacity = ResourceCapacity(gpus=gpus, free_gpus=gpus)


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
    assert candidate.capacity is not None
    if not candidate.capacity.fits(req):
        return False
    return True


def score(candidate: Candidate, *, user_id: int, req: ResourceRequest | None = None) -> float:
    value = 0.0
    if candidate.owner_id == user_id:
        value += 100.0  # prefer the user's own hardware
    else:
        value += 20.0 * candidate.reputation  # then nodes with a better record
    value -= 10.0 * candidate.active  # spread load
    assert candidate.capacity is not None
    mem = candidate.capacity.max_free_gpu_memory_mb if candidate.capacity.free_gpus else candidate.gpu_memory_mb
    value += mem / 1024.0  # then the bigger GPU
    if req is not None and req.preferred_accelerator_models and req.effective_gpu_count > 0:
        selected = candidate.capacity.select_gpus(req)
        if selected and all(g.matches_preference(req) for g in selected):
            value += 15.0  # soft preference boost (R01)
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
    pool.sort(key=lambda c: (-score(c, user_id=user_id, req=req), c.server_id))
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
        total = sum(score(c, user_id=user_id, req=req) for c in chosen)
        if total > best_score:
            best, best_score = chosen, total
    return best
