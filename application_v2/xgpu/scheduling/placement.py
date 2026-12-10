"""Choosing servers for a task group: filter -> score, all-or-nothing for gangs (S03 + S04).

Pure functions over plain data, so the policy is unit-testable without a database and shared
identically by the scheduler reconciler, preemption simulation and dry-run placement API (DRY).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

from xgpu.scheduling.resources import GPUDevice, ResourceCapacity, ResourceRequest
from xgpu.scheduling.selectors import (
    NO_PLACEMENT,
    PendingReason,
    PlacementConstraints,
    PlacementDecision,
    Taint,
    TaintEffect,
)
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
    # S03: ComputePool & selector metadata (defaults preserve full backward compatibility)
    pool_name: str | None = None
    pool_workload_kind: str = "general"
    pool_access_allowed: bool = True
    region: str = "default"
    labels: dict[str, str] = field(default_factory=dict)
    taints: tuple[Taint, ...] = ()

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
    """Per-group limits on top of the workload's requirements (verification, billing, quotas, S03 pools)."""

    exclude_servers: frozenset[int] = frozenset()
    exclude_owners: frozenset[int] = frozenset()
    min_reputation: float = 0.0
    own_nodes_only: bool = False  # user is out of credits or at guest quota: only their own nodes take it
    placement: PlacementConstraints = NO_PLACEMENT
    credits_blocked: bool = False
    quota_blocked: bool = False


NO_CONSTRAINTS = Constraints()


def _unmet_resource_reasons(capacity: ResourceCapacity, req: ResourceRequest) -> list[str]:
    reasons: list[str] = []
    if req.cpu_cores > 0 and capacity.free_cpu_cores + 1e-6 < req.cpu_cores:
        reasons.append("cpu_insufficient")
    if req.ram_mb > 0 and capacity.free_ram_mb < req.ram_mb:
        reasons.append("ram_insufficient")
    needed = req.effective_gpu_count
    if needed > 0:
        if capacity.select_gpus(req) is None:
            # Classify specifically why GPUs didn't match so the histogram & PendingReason are precise
            free_gpus = capacity.free_gpus
            if len(free_gpus) < needed:
                reasons.append("gpu_count")
            elif req.accelerator_vendor and sum(
                1 for g in free_gpus if g.vendor.lower() == req.accelerator_vendor.lower()
            ) < needed:
                reasons.append("gpu_vendor")
            elif req.accelerator_models and sum(
                1
                for g in free_gpus
                if any(m.lower() in g.name.lower() for m in req.accelerator_models)
            ) < needed:
                reasons.append("gpu_model")
            elif req.min_gpu_memory_mb and sum(
                1 for g in free_gpus if g.memory_mb >= req.min_gpu_memory_mb
            ) < needed:
                reasons.append("gpu_memory")
            else:
                reasons.append("gpu_count")
    return reasons


def diagnose_candidate(
    candidate: Candidate,
    *,
    user_id: int,
    workload: str,
    req: Requirements,
    limits: Constraints = NO_CONSTRAINTS,
    target_pool: str | None = None,
) -> list[str]:
    """Return all unmet requirement keys for ``candidate`` (empty list means eligible)."""
    placement = limits.placement
    effective_req = placement.effective_requirements(req)
    reasons: list[str] = []

    # 1. Pool & selector policy constraints (S03)
    if target_pool is not None and candidate.pool_name != target_pool:
        reasons.append("pool_mismatch")
    if not candidate.pool_access_allowed and candidate.owner_id != user_id:
        reasons.append("pool_access_denied")
    if placement.region is not None and candidate.region != placement.region:
        reasons.append("region_mismatch")
    if placement.workload_kind is not None and candidate.pool_workload_kind != placement.workload_kind.value:
        reasons.append("workload_kind_mismatch")
    for key, expected in placement.node_selector:
        if candidate.labels.get(key) != expected:
            reasons.append("label_mismatch")
            break
    for taint in candidate.taints:
        if taint.effect == TaintEffect.NO_SCHEDULE and not placement.tolerates(taint):
            reasons.append("taint_not_tolerated")
            break

    # 2. Access, ownership, billing/quota & verification policy
    if not (candidate.owner_id == user_id or candidate.is_shared or candidate.in_user_groups):
        reasons.append("access_denied")
    if limits.own_nodes_only and candidate.owner_id != user_id:
        if limits.credits_blocked:
            reasons.append("credits_insufficient")
        elif limits.quota_blocked:
            reasons.append("guest_quota_exceeded")
        else:
            reasons.append("own_nodes_only")
    if candidate.server_id in limits.exclude_servers or candidate.owner_id in limits.exclude_owners:
        reasons.append("excluded")
    if candidate.owner_id != user_id and candidate.reputation < limits.min_reputation:
        reasons.append("reputation")

    # 3. Workload capability
    if workload not in candidate.capabilities:
        reasons.append("capability_missing")

    # 4. Capacity & hardware vector (R01 + R02)
    if candidate.free_slots <= 0:
        reasons.append("slots_busy")
    assert candidate.capacity is not None
    reasons.extend(_unmet_resource_reasons(candidate.capacity, effective_req))
    return reasons


def eligible(
    candidate: Candidate,
    *,
    user_id: int,
    workload: str,
    req: Requirements,
    limits: Constraints = NO_CONSTRAINTS,
    target_pool: str | None = None,
) -> bool:
    return not diagnose_candidate(
        candidate,
        user_id=user_id,
        workload=workload,
        req=req,
        limits=limits,
        target_pool=target_pool,
    )


def score(
    candidate: Candidate,
    *,
    user_id: int,
    req: ResourceRequest | None = None,
    placement: PlacementConstraints = NO_PLACEMENT,
) -> float:
    value = 0.0
    if candidate.owner_id == user_id:
        value += 100.0  # prefer the user's own hardware
    else:
        value += 20.0 * candidate.reputation  # then nodes with a better record
    value -= 10.0 * candidate.active  # spread load
    assert candidate.capacity is not None
    mem = candidate.capacity.max_free_gpu_memory_mb if candidate.capacity.free_gpus else candidate.gpu_memory_mb
    value += mem / 1024.0  # then the bigger GPU
    if req is not None:
        effective_req = placement.effective_requirements(req)
        if effective_req.preferred_accelerator_models and effective_req.effective_gpu_count > 0:
            selected = candidate.capacity.select_gpus(effective_req)
            if selected and all(g.matches_preference(effective_req) for g in selected):
                value += 15.0  # soft preference boost (R01)
    # Soft taint penalty: untolerated PreferNoSchedule strongly discourages placement without hard rejection
    for taint in candidate.taints:
        if taint.effect == TaintEffect.PREFER_NO_SCHEDULE and not placement.tolerates(taint):
            value -= 200.0
    return value


def _select_from_eligible(
    pool: list[Candidate],
    *,
    size: int,
    user_id: int,
    req: Requirements,
    placement: PlacementConstraints,
) -> tuple[list[Candidate] | None, dict[str, int]]:
    """Choose ``size`` nodes from already-eligible candidates, returning gang diagnostics on failure."""
    pool.sort(key=lambda c: (-score(c, user_id=user_id, req=req, placement=placement), c.server_id))
    if size <= 1:
        return (pool[:1] if pool else None), {}

    extra_hist: dict[str, int] = {}
    addressable = [c for c in pool if c.address]
    missing_addr = len(pool) - len(addressable)
    if missing_addr > 0:
        extra_hist["gang_missing_address"] = missing_addr

    by_site: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in addressable:
        by_site[candidate.site].append(candidate)
    best: list[Candidate] | None = None
    best_score = float("-inf")
    for site in sorted(by_site):
        members = by_site[site]
        if len(members) < size:
            continue
        chosen = members[:size]
        total = sum(score(c, user_id=user_id, req=req, placement=placement) for c in chosen)
        if total > best_score:
            best, best_score = chosen, total
    if best is None and pool:
        extra_hist["gang_site_insufficient"] = len(by_site) or 1
    return best, extra_hist


_GPU_REASONS = frozenset({"gpu_count", "gpu_memory", "gpu_model", "gpu_vendor"})
_CAPACITY_REASONS = frozenset({"slots_busy", "cpu_insufficient", "ram_insufficient"})
_POLICY_REASONS = frozenset(
    {
        "pool_mismatch",
        "pool_access_denied",
        "region_mismatch",
        "workload_kind_mismatch",
        "label_mismatch",
        "taint_not_tolerated",
        "access_denied",
        "own_nodes_only",
        "excluded",
        "reputation",
    }
)


def _classify_pending_reason(
    candidates: list[Candidate],
    *,
    size: int,
    user_id: int,
    workload: str,
    req: Requirements,
    limits: Constraints,
    histogram: Counter[str],
    eligible_count: int,
) -> tuple[PendingReason, str]:
    if not candidates:
        return PendingReason.NO_CAPACITY, "No online compute nodes are currently available"

    # 1. Check whether credits or guest quota are the decisive blocker
    if limits.own_nodes_only and (limits.credits_blocked or limits.quota_blocked):
        relaxed = replace(limits, own_nodes_only=False, credits_blocked=False, quota_blocked=False)
        for target_pool in limits.placement.pool_attempt_order():
            relaxed_pool = [
                c
                for c in candidates
                if eligible(c, user_id=user_id, workload=workload, req=req, limits=relaxed, target_pool=target_pool)
            ]
            chosen, _ = _select_from_eligible(
                relaxed_pool, size=size, user_id=user_id, req=req, placement=limits.placement
            )
            if chosen:
                if limits.credits_blocked:
                    return (
                        PendingReason.CREDITS,
                        "Insufficient credit balance to schedule on shared or group compute nodes",
                    )
                return (
                    PendingReason.QUOTA,
                    "Active guest task quota reached; waiting for running guest tasks to complete",
                )

    # 2. Gang placement failed even though individual nodes were eligible
    if size > 1 and eligible_count > 0:
        return (
            PendingReason.NO_COMPATIBLE_SITE,
            f"Need {size} addressable eligible nodes on a single site (found {eligible_count} eligible across sites)",
        )

    # 3. Inspect per-node failures in priority order: nodes that passed policy & capability first
    any_passed_policy = False
    passed_policy_gpu_fail = False
    passed_policy_cap_fail = False
    for c in candidates:
        for target_pool in limits.placement.pool_attempt_order():
            reasons = set(
                diagnose_candidate(
                    c, user_id=user_id, workload=workload, req=req, limits=limits, target_pool=target_pool
                )
            )
            if not (reasons & _POLICY_REASONS) and "capability_missing" not in reasons:
                any_passed_policy = True
                if reasons & _GPU_REASONS:
                    passed_policy_gpu_fail = True
                if reasons & _CAPACITY_REASONS:
                    passed_policy_cap_fail = True

    if any_passed_policy:
        if passed_policy_gpu_fail and not passed_policy_cap_fail:
            return (
                PendingReason.GPU_COUNT,
                "No accessible node currently has enough free matching GPUs for the request",
            )
        if passed_policy_cap_fail:
            return (
                PendingReason.NO_CAPACITY,
                "Matching compute nodes are currently busy (slots, CPU, or RAM exhausted)",
            )
        if passed_policy_gpu_fail:
            return (
                PendingReason.GPU_COUNT,
                "Matching compute nodes do not have enough free GPUs satisfying the request",
            )

    if any(histogram.get(k, 0) > 0 for k in _POLICY_REASONS):
        if histogram.get("pool_access_denied", 0) > 0:
            return PendingReason.POLICY, "Pool access policy denies scheduling on the requested pool"
        if histogram.get("pool_mismatch", 0) > 0 and limits.placement.pool:
            return (
                PendingReason.POLICY,
                f"No eligible node in pool '{limits.placement.pool}' (and no declared fallback matched)",
            )
        if histogram.get("taint_not_tolerated", 0) > 0:
            return PendingReason.POLICY, "Candidate nodes have taints not tolerated by this job"
        if histogram.get("region_mismatch", 0) > 0 or histogram.get("label_mismatch", 0) > 0:
            return PendingReason.POLICY, "No accessible node matches the requested region or label selectors"
        return PendingReason.POLICY, "Placement blocked by pool, ownership, taint, or verification policy"

    if histogram.get("capability_missing", 0) > 0:
        return PendingReason.CAPABILITY, f"No accessible online node advertises capability '{workload}'"

    if any(histogram.get(k, 0) > 0 for k in _GPU_REASONS):
        return PendingReason.GPU_COUNT, "No node satisfies the requested GPU count, memory, vendor, or model"

    return PendingReason.NO_CAPACITY, "No node has sufficient free capacity right now"


def evaluate_placement(
    candidates: list[Candidate],
    *,
    size: int,
    user_id: int,
    workload: str,
    req: Requirements,
    limits: Constraints = NO_CONSTRAINTS,
) -> tuple[list[Candidate] | None, PlacementDecision]:
    """Evaluate placement for a task group, returning both chosen candidates and a structured decision."""
    placement = limits.placement
    pool_order = placement.pool_attempt_order()
    histogram: Counter[str] = Counter()
    best_eligible_count = 0

    for idx, target_pool in enumerate(pool_order):
        pool_eligible: list[Candidate] = []
        attempt_hist: Counter[str] = Counter()
        for candidate in candidates:
            reasons = diagnose_candidate(
                candidate,
                user_id=user_id,
                workload=workload,
                req=req,
                limits=limits,
                target_pool=target_pool,
            )
            if not reasons:
                pool_eligible.append(candidate)
            else:
                for reason in reasons:
                    attempt_hist[reason] += 1

        chosen, gang_hist = _select_from_eligible(
            pool_eligible, size=size, user_id=user_id, req=req, placement=placement
        )
        for k, v in gang_hist.items():
            attempt_hist[k] += v

        if chosen is not None:
            matched_pool = target_pool or chosen[0].pool_name
            decision = PlacementDecision(
                schedulable=True,
                chosen_server_ids=tuple(c.server_id for c in chosen),
                chosen_site=chosen[0].site,
                matched_pool=matched_pool,
                used_fallback=idx > 0,
                pending_reason=None,
                detail=None,
                unmet_requirements={},
                evaluated_nodes=len(candidates),
                eligible_nodes=len(pool_eligible),
                quota_blocked=limits.quota_blocked,
                credits_blocked=limits.credits_blocked,
                gang_size=size,
            )
            return chosen, decision

        # Keep primary pool diagnostics (or aggregate if no primary pool was specified)
        if idx == 0:
            histogram = attempt_hist
            best_eligible_count = len(pool_eligible)
        else:
            best_eligible_count = max(best_eligible_count, len(pool_eligible))

    reason, detail = _classify_pending_reason(
        candidates,
        size=size,
        user_id=user_id,
        workload=workload,
        req=req,
        limits=limits,
        histogram=histogram,
        eligible_count=best_eligible_count,
    )
    decision = PlacementDecision(
        schedulable=False,
        chosen_server_ids=(),
        chosen_site=None,
        matched_pool=None,
        used_fallback=False,
        pending_reason=reason,
        detail=detail,
        unmet_requirements=dict(histogram),
        evaluated_nodes=len(candidates),
        eligible_nodes=best_eligible_count,
        quota_blocked=limits.quota_blocked,
        credits_blocked=limits.credits_blocked,
        gang_size=size,
    )
    return None, decision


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
    chosen, _decision = evaluate_placement(
        candidates,
        size=size,
        user_id=user_id,
        workload=workload,
        req=req,
        limits=limits,
    )
    return chosen
