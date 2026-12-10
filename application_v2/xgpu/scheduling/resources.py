"""Declarative resource requests, hardware capacities and GPU device selection (R01 + R02).

Pure immutable value objects with zero database or framework coupling so admission validation,
scheduler placement, preemption simulation and agent wire serialization share a single source
of truth (DRY).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_RAM_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(kib|kb|k|mib|mb|m|gib|gb|g|tib|tb|t)?\s*$", re.IGNORECASE)


def parse_ram_mb(raw: Any) -> int:
    """Parse a server's reported RAM string (e.g. ``'64.0GB'``, ``'65536MiB'``) into MiB."""
    if raw is None:
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    match = _RAM_RE.match(str(raw))
    if not match:
        return 0
    value = float(match.group(1))
    unit = (match.group(2) or "mb").lower()
    if unit in ("k", "kb", "kib"):
        return max(0, int(value / 1024))
    if unit in ("m", "mb", "mib"):
        return max(0, int(value))
    if unit in ("g", "gb", "gib"):
        return max(0, int(round(value * 1024)))
    if unit in ("t", "tb", "tib"):
        return max(0, int(round(value * 1024 * 1024)))
    return 0


def parse_cpu_cores(raw: Any) -> float:
    """Parse a server's reported CPU dict/number into logical CPU cores."""
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    if isinstance(raw, dict):
        for key in ("logical_cores", "cores", "count", "cpus"):
            val = raw.get(key)
            if val is not None:
                try:
                    return max(0.0, float(val))
                except (TypeError, ValueError):
                    continue
    return 0.0


@dataclass(frozen=True)
class GPUDevice:
    """One physical GPU reported by an agent (R02)."""

    uuid: str
    index: int
    name: str
    memory_mb: int
    vendor: str = "nvidia"

    def matches(self, req: ResourceRequest) -> bool:
        if req.min_gpu_memory_mb and self.memory_mb < req.min_gpu_memory_mb:
            return False
        if req.accelerator_vendor and self.vendor.lower() != req.accelerator_vendor.lower():
            return False
        if req.accelerator_models:
            lowered = self.name.lower()
            if not any(model.lower() in lowered for model in req.accelerator_models):
                return False
        return True

    def matches_preference(self, req: ResourceRequest) -> bool:
        if not req.preferred_accelerator_models:
            return False
        lowered = self.name.lower()
        return any(model.lower() in lowered for model in req.preferred_accelerator_models)


def parse_gpu_devices(server_id: int, raw_gpus: list[dict[str, Any]] | None) -> tuple[GPUDevice, ...]:
    """Turn a server's ``gpu`` JSON inventory into typed :class:`GPUDevice` value objects.

    Older agents that do not yet report hardware UUIDs receive a deterministic synthetic UUID
    scoped to ``(server_id, index)`` so fencing and per-device leases still operate cleanly.
    """
    devices: list[GPUDevice] = []
    seen_uuids: set[str] = set()
    for pos, entry in enumerate(raw_gpus or []):
        if not isinstance(entry, dict):
            continue
        raw_index = entry.get("index")
        try:
            idx = int(raw_index) if raw_index is not None else pos
        except (TypeError, ValueError):
            idx = pos
        try:
            mem = max(0, int(float(entry.get("memory", 0))))
        except (TypeError, ValueError):
            mem = 0
        raw_uuid = str(entry.get("uuid") or "").strip()
        uuid = raw_uuid or f"gpu-{server_id}-{idx}"
        if uuid in seen_uuids:
            uuid = f"{uuid}-{pos}"
        seen_uuids.add(uuid)
        name = str(entry.get("name") or "GPU").strip()
        vendor = str(entry.get("vendor") or "nvidia").strip().lower()
        devices.append(GPUDevice(uuid=uuid, index=idx, name=name, memory_mb=mem, vendor=vendor))
    return tuple(devices)


@dataclass(frozen=True)
class ResourceRequest:
    """Declarative resource vector required by a task (R01).

    Hard constraints determine admission/eligibility; soft preferences influence scoring only.
    Backward-compatible with the original ``Requirements(gpu=..., min_gpu_memory_mb=...)``.
    """

    # Hard constraints
    gpu: bool = True
    min_gpu_memory_mb: int = 0
    gpu_count: int | None = None
    cpu_cores: float = 0.0
    ram_mb: int = 0
    accelerator_vendor: str | None = None
    accelerator_models: tuple[str, ...] = ()

    # Soft preferences (scoring tie-breaker, never rejects an otherwise eligible host)
    preferred_accelerator_models: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.gpu_count is None:
            resolved_count = 1 if self.gpu else 0
            object.__setattr__(self, "gpu_count", resolved_count)
        else:
            if self.gpu_count < 0:
                raise ValueError("gpu_count must be >= 0")
            if self.gpu_count == 0 and self.gpu:
                object.__setattr__(self, "gpu", False)
            elif self.gpu_count > 0 and not self.gpu:
                object.__setattr__(self, "gpu", True)

        if self.min_gpu_memory_mb < 0:
            raise ValueError("min_gpu_memory_mb must be >= 0")
        if self.cpu_cores < 0:
            raise ValueError("cpu_cores must be >= 0")
        if self.ram_mb < 0:
            raise ValueError("ram_mb must be >= 0")
        if not isinstance(self.accelerator_models, tuple):
            object.__setattr__(self, "accelerator_models", tuple(self.accelerator_models))
        if not isinstance(self.preferred_accelerator_models, tuple):
            object.__setattr__(self, "preferred_accelerator_models", tuple(self.preferred_accelerator_models))
        if self.accelerator_vendor is not None:
            vendor = self.accelerator_vendor.strip().lower()
            object.__setattr__(self, "accelerator_vendor", vendor or None)

    @property
    def effective_gpu_count(self) -> int:
        return int(self.gpu_count or 0)

    def to_wire(self) -> dict[str, Any]:
        """Serialize for the agent heartbeat assignment payload (backward compatible with v1)."""
        return {
            "gpu": self.gpu,
            "gpu_count": self.effective_gpu_count,
            "min_gpu_memory_mb": self.min_gpu_memory_mb,
            "cpu_cores": self.cpu_cores,
            "ram_mb": self.ram_mb,
            "accelerator_vendor": self.accelerator_vendor,
            "accelerator_models": list(self.accelerator_models),
            "preferred_accelerator_models": list(self.preferred_accelerator_models),
        }


@dataclass(frozen=True)
class ResourceCapacity:
    """Available and total compute resources on one server (R01 + R02)."""

    total_cpu_cores: float = 0.0
    free_cpu_cores: float = 0.0
    total_ram_mb: int = 0
    free_ram_mb: int = 0
    gpus: tuple[GPUDevice, ...] = ()
    free_gpus: tuple[GPUDevice, ...] = ()

    @property
    def max_free_gpu_memory_mb(self) -> int:
        return max((g.memory_mb for g in self.free_gpus), default=0)

    def select_gpus(self, req: ResourceRequest) -> tuple[GPUDevice, ...] | None:
        """Select ``req.effective_gpu_count`` disjoint free GPUs satisfying hard constraints.

        Prefers devices matching ``preferred_accelerator_models`` first, then smallest sufficient
        VRAM (reduces fragmentation), then lowest device index for determinism.
        """
        needed = req.effective_gpu_count
        if needed <= 0:
            return ()
        matching = [g for g in self.free_gpus if g.matches(req)]
        if len(matching) < needed:
            return None
        matching.sort(key=lambda g: (0 if g.matches_preference(req) else 1, g.memory_mb, g.index, g.uuid))
        return tuple(matching[:needed])

    def fits(self, req: ResourceRequest) -> bool:
        """True iff the server currently has enough free CPU, RAM and matching GPUs for ``req``."""
        if req.cpu_cores > 0 and self.free_cpu_cores + 1e-6 < req.cpu_cores:
            return False
        if req.ram_mb > 0 and self.free_ram_mb < req.ram_mb:
            return False
        return self.select_gpus(req) is not None

    def reserve(self, *, cpu_cores: float, ram_mb: int, gpu_uuids: tuple[str, ...] | list[str]) -> ResourceCapacity:
        """Return updated capacity after atomically reserving a resource vector."""
        taken = set(gpu_uuids)
        return ResourceCapacity(
            total_cpu_cores=self.total_cpu_cores,
            free_cpu_cores=max(0.0, self.free_cpu_cores - max(0.0, cpu_cores)),
            total_ram_mb=self.total_ram_mb,
            free_ram_mb=max(0, self.free_ram_mb - max(0, ram_mb)),
            gpus=self.gpus,
            free_gpus=tuple(g for g in self.free_gpus if g.uuid not in taken),
        )

    def release(self, *, cpu_cores: float, ram_mb: int, gpu_uuids: tuple[str, ...] | list[str]) -> ResourceCapacity:
        """Return updated capacity after releasing a previously reserved resource vector."""
        released = set(gpu_uuids)
        current_free = {g.uuid for g in self.free_gpus}
        restored = tuple(g for g in self.gpus if g.uuid in current_free or g.uuid in released)
        new_cpu = self.free_cpu_cores + max(0.0, cpu_cores)
        if self.total_cpu_cores > 0:
            new_cpu = min(self.total_cpu_cores, new_cpu)
        new_ram = self.free_ram_mb + max(0, ram_mb)
        if self.total_ram_mb > 0:
            new_ram = min(self.total_ram_mb, new_ram)
        return ResourceCapacity(
            total_cpu_cores=self.total_cpu_cores,
            free_cpu_cores=new_cpu,
            total_ram_mb=self.total_ram_mb,
            free_ram_mb=new_ram,
            gpus=self.gpus,
            free_gpus=restored,
        )
