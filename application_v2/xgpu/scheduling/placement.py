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


def eligible(candidate: Candidate, *, user_id: int, workload: str, req: Requirements) -> bool:
    if candidate.free_slots <= 0:
        return False
    if workload not in candidate.capabilities:
        return False
    if not (candidate.owner_id == user_id or candidate.is_shared or candidate.in_user_groups):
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
    value -= 10.0 * candidate.active  # spread load
    value += candidate.gpu_memory_mb / 1024.0  # then the bigger GPU
    return value


def place_group(
    candidates: list[Candidate], *, size: int, user_id: int, workload: str, req: Requirements
) -> list[Candidate] | None:
    """Pick ``size`` distinct servers, or None when the whole group cannot start now.

    For size > 1 (gangs, e.g. multi-node DDP) all servers must share one site, because the
    processes need direct, low-latency connectivity to each other.
    """
    pool = [c for c in candidates if eligible(c, user_id=user_id, workload=workload, req=req)]
    pool.sort(key=lambda c: (-score(c, user_id=user_id), c.server_id))
    if size <= 1:
        return pool[:1] or None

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
