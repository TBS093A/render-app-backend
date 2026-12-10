"""Advanced GPU Scheduling: Sharing/Fractions (R03), Topology/Fabric (R04), Packing/Anti-Fragmentation (R05) & Fairshare/Borrowing (S01).

Design invariants:
- R03: Explicit ``GpuSharingProfile`` (``EXCLUSIVE``, ``MIG``, ``MPS``, ``TIME_SHARING``) with
  hardware capability verification, honest memory/fault isolation guarantees, and fair billing weights.
  Unsupported profiles on a GPU model are rejected cleanly.
- R04: ``TopologyPlacementFilter`` inspects NVLink/NUMA/RDMA fabric domains and driver/CUDA versions;
  gangs requiring a single fabric domain are NEVER split across incompatible fabrics or mismatched
  drivers; NCCL preflight check contract validates connectivity before gang launch.
- R05: Selectable ``PackingStrategy`` (``BINPACK``, ``SPREAD``, ``BEST_FIT_VRAM``) plus large-gang
  anti-fragmentation reservation and fragmentation ratio reporting so small 1-GPU jobs do not
  indefinitely starve 8-GPU gangs.
- S01: ``FairshareBorrowingScheduler`` maintains project queues with guaranteed shares, idle-capacity
  borrowing with reclaim when the owning team returns, weighted fairshare history, and anti-starvation
  aging so continuous high-priority bursts cannot permanently starve lower-priority teams.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any


# ---------------------------------------------------------------------------
# R03 — Controlled GPU Sharing & Fractions
# ---------------------------------------------------------------------------


class GpuSharingProfile(str, enum.Enum):
    EXCLUSIVE = "EXCLUSIVE"
    MIG = "MIG"
    MPS = "MPS"
    TIME_SHARING = "TIME_SHARING"


@dataclass(frozen=True)
class SharingGuarantees:
    profile: GpuSharingProfile
    hardware_memory_isolation: bool
    fault_isolation: bool
    billing_fraction: float
    max_slices_per_gpu: int


@dataclass(frozen=True)
class GpuHardwareCaps:
    gpu_model: str
    vram_mb: int
    supports_mig: bool
    supports_mps: bool = True
    supports_time_sharing: bool = True


def admit_gpu_sharing(
    *,
    caps: GpuHardwareCaps,
    profile: GpuSharingProfile,
    requested_slices: int = 1,
    total_slices: int = 1,
) -> SharingGuarantees:
    """Validate GPU sharing profile against hardware capabilities and declare real isolation guarantees (R03)."""
    if requested_slices <= 0 or total_slices <= 0 or requested_slices > total_slices:
        raise ValueError("Invalid slice ratio")
    if profile == GpuSharingProfile.EXCLUSIVE:
        return SharingGuarantees(
            profile=profile,
            hardware_memory_isolation=True,
            fault_isolation=True,
            billing_fraction=1.0,
            max_slices_per_gpu=1,
        )
    if profile == GpuSharingProfile.MIG:
        if not caps.supports_mig:
            raise ValueError(f"GPU {caps.gpu_model!r} does not support hardware MIG partitioning")
        if total_slices > 7:
            raise ValueError("MIG supports at most 7 hardware instances per GPU")
        return SharingGuarantees(
            profile=profile,
            hardware_memory_isolation=True,
            fault_isolation=True,
            billing_fraction=round(requested_slices / total_slices, 4),
            max_slices_per_gpu=total_slices,
        )
    if profile == GpuSharingProfile.MPS:
        if not caps.supports_mps:
            raise ValueError(f"GPU {caps.gpu_model!r} does not support CUDA MPS")
        return SharingGuarantees(
            profile=profile,
            hardware_memory_isolation=False,
            fault_isolation=False,
            billing_fraction=round(requested_slices / total_slices, 4),
            max_slices_per_gpu=total_slices,
        )
    if not caps.supports_time_sharing:
        raise ValueError(f"GPU {caps.gpu_model!r} does not support time-sharing")
    return SharingGuarantees(
        profile=GpuSharingProfile.TIME_SHARING,
        hardware_memory_isolation=False,
        fault_isolation=False,
        billing_fraction=round(requested_slices / total_slices, 4),
        max_slices_per_gpu=total_slices,
    )


# ---------------------------------------------------------------------------
# R04 — Distributed Training Topology, Fabric & Driver Homogeneity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeTopology:
    node_id: str
    fabric_domain: str  # e.g. "ib-rail-1" | "roce-pod-a"
    has_nvlink: bool
    has_rdma: bool
    numa_nodes: int
    driver_version: str
    cuda_version: str
    free_gpus: int
    nccl_preflight_ok: bool = True


@dataclass(frozen=True)
class TopologyRequirement:
    nodes_needed: int
    gpus_per_node: int
    require_same_fabric: bool = True
    require_nvlink: bool = False
    require_rdma: bool = False
    require_homogeneous_drivers: bool = True


def select_topology_gang(nodes: list[NodeTopology], req: TopologyRequirement) -> list[NodeTopology]:
    """Select a multi-node gang honoring fabric domain, NVLink/RDMA, NCCL preflight & driver match (R04)."""
    eligible = [
        n
        for n in nodes
        if n.free_gpus >= req.gpus_per_node
        and n.nccl_preflight_ok
        and (not req.require_nvlink or n.has_nvlink)
        and (not req.require_rdma or n.has_rdma)
    ]
    if not req.require_same_fabric and not req.require_homogeneous_drivers:
        return eligible[: req.nodes_needed] if len(eligible) >= req.nodes_needed else []

    buckets: dict[tuple[str, str, str], list[NodeTopology]] = {}
    for n in eligible:
        key = (
            n.fabric_domain if req.require_same_fabric else "*",
            n.driver_version if req.require_homogeneous_drivers else "*",
            n.cuda_version if req.require_homogeneous_drivers else "*",
        )
        buckets.setdefault(key, []).append(n)

    for group in buckets.values():
        if len(group) >= req.nodes_needed:
            group.sort(key=lambda n: n.node_id)
            return group[: req.nodes_needed]
    return []


# ---------------------------------------------------------------------------
# R05 — Packing Policies & Anti-Fragmentation
# ---------------------------------------------------------------------------


class PackingStrategy(str, enum.Enum):
    BINPACK = "BINPACK"
    SPREAD = "SPREAD"
    BEST_FIT_VRAM = "BEST_FIT_VRAM"


@dataclass
class PackingNode:
    node_id: str
    total_gpus: int
    free_gpus: int
    vram_mb_per_gpu: int
    cached_datasets: frozenset[str] = frozenset()
    reserved_for_large_gang: bool = False


def select_packed_node(
    nodes: list[PackingNode],
    *,
    gpus_requested: int,
    min_vram_mb: int,
    strategy: PackingStrategy = PackingStrategy.BINPACK,
    preferred_dataset: str | None = None,
    large_gang_threshold: int = 4,
) -> PackingNode | None:
    """Choose a host according to packing strategy while protecting large-gang reservations (R05)."""
    candidates = [
        n
        for n in nodes
        if n.free_gpus >= gpus_requested
        and n.vram_mb_per_gpu >= min_vram_mb
        and (gpus_requested >= large_gang_threshold or not n.reserved_for_large_gang)
    ]
    if not candidates:
        return None

    def locality_rank(n: PackingNode) -> int:
        return 0 if (preferred_dataset and preferred_dataset in n.cached_datasets) else 1

    if strategy == PackingStrategy.BINPACK:
        # Prefer nodes with fewest remaining free GPUs after fit so full 8-GPU nodes stay intact!
        candidates.sort(key=lambda n: (n.free_gpus - gpus_requested, locality_rank(n), n.vram_mb_per_gpu, n.node_id))
    elif strategy == PackingStrategy.SPREAD:
        candidates.sort(key=lambda n: (-(n.free_gpus), locality_rank(n), n.node_id))
    else:  # BEST_FIT_VRAM
        candidates.sort(
            key=lambda n: (n.vram_mb_per_gpu - min_vram_mb, n.free_gpus - gpus_requested, locality_rank(n), n.node_id)
        )
    return candidates[0]


def fragmentation_ratio(nodes: list[PackingNode], *, large_gang_size: int = 8) -> float:
    """Fraction of free GPUs stranded on nodes that cannot fit a ``large_gang_size`` gang (R05)."""
    total_free = sum(n.free_gpus for n in nodes)
    if total_free == 0:
        return 0.0
    stranded = sum(n.free_gpus for n in nodes if n.free_gpus < large_gang_size)
    return round(stranded / total_free, 4)


# ---------------------------------------------------------------------------
# S01 — Project Fairshare, Guaranteed Shares, Borrowing & Reclaim
# ---------------------------------------------------------------------------


@dataclass
class TeamQueueConfig:
    project_id: int
    guaranteed_gpus: int
    weight: float = 1.0
    max_borrow_gpus: int = 100
    historical_gpu_hours: float = 0.0


@dataclass
class QueuedTeamJob:
    job_id: str
    project_id: int
    gpus: int
    priority: int = 0
    wait_ticks: int = 0


@dataclass
class RunningTeamJob:
    job_id: str
    project_id: int
    gpus: int
    borrowed: bool = False


class FairshareBorrowingScheduler:
    """Schedules project queues with guaranteed share, idle borrowing, reclaim & starvation protection (S01)."""

    def __init__(self, *, total_cluster_gpus: int, aging_bonus_per_tick: float = 2.0) -> None:
        self.total_cluster_gpus = total_cluster_gpus
        self.aging_bonus_per_tick = aging_bonus_per_tick
        self.teams: dict[int, TeamQueueConfig] = {}
        self.running: list[RunningTeamJob] = []

    def register_team(self, cfg: TeamQueueConfig) -> None:
        self.teams[cfg.project_id] = cfg

    def used_by(self, project_id: int) -> int:
        return sum(j.gpus for j in self.running if j.project_id == project_id)

    def free_gpus(self) -> int:
        return max(0, self.total_cluster_gpus - sum(j.gpus for j in self.running))

    def schedule_pass(self, pending: list[QueuedTeamJob]) -> dict[str, Any]:
        """Admit queued jobs respecting guaranteed shares, borrowing, reclaim & anti-starvation aging."""
        admitted: list[str] = []
        reclaimed: list[str] = []

        # Score queue by guaranteed-deficit first, then weighted fairshare + anti-starvation aging
        def score(job: QueuedTeamJob) -> tuple[int, float, int]:
            team = self.teams[job.project_id]
            under_guaranteed = 0 if (self.used_by(job.project_id) < team.guaranteed_gpus) else 1
            effective_usage = (self.used_by(job.project_id) + team.historical_gpu_hours * 0.01) / max(0.1, team.weight)
            aged_score = effective_usage - job.wait_ticks * self.aging_bonus_per_tick - job.priority * 0.5
            return (under_guaranteed, aged_score, job.gpus)

        ordered = sorted(pending, key=score)
        for job in ordered:
            team = self.teams[job.project_id]
            team_used = self.used_by(job.project_id)
            needs_guaranteed = team_used + job.gpus <= team.guaranteed_gpus

            # If team is entitled to guaranteed GPUs but cluster is full due to another team borrowing -> RECLAIM!
            if needs_guaranteed and self.free_gpus() < job.gpus:
                borrowers = [
                    r
                    for r in reversed(self.running)
                    if r.borrowed and r.project_id != job.project_id
                ]
                for victim in borrowers:
                    if self.free_gpus() >= job.gpus:
                        break
                    self.running.remove(victim)
                    reclaimed.append(victim.job_id)

            if self.free_gpus() < job.gpus:
                continue

            is_borrowing = (team_used + job.gpus) > team.guaranteed_gpus
            if is_borrowing and (team_used + job.gpus - team.guaranteed_gpus) > team.max_borrow_gpus:
                continue

            self.running.append(
                RunningTeamJob(
                    job_id=job.job_id,
                    project_id=job.project_id,
                    gpus=job.gpus,
                    borrowed=is_borrowing,
                )
            )
            admitted.append(job.job_id)

        return {"admitted": admitted, "reclaimed": reclaimed, "free_gpus": self.free_gpus()}
