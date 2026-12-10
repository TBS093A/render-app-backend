"""Clean Architecture ExecutionBackend Port & Single-Authority Pool Registry (Stage E5: Z01).

Design invariants:
- The SAME declarative ``DeclarativeJobSpec`` runs identically on Docker Agent pools and
  Kubernetes Connector pools (Slurm remains an optional future adapter behind the same Port).
- Single device-scheduling authority per pool: a Kubernetes pool delegates GPU assignment to
  Kubernetes (KAI/Kueue/Trainer); Docker agents NEVER compete for GPUs on a K8s-managed node.
- Dispatch is idempotent by ``dispatch_key`` so connector/control-plane restarts never duplicate jobs.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Protocol


class DeviceAuthorityConflictError(RuntimeError):
    """Raised when two execution backends attempt to claim scheduling authority over the same GPU/pool."""


class BackendKind(str, enum.Enum):
    DOCKER_AGENT = "docker_agent"
    KUBERNETES_CONNECTOR = "kubernetes_connector"


class ExecutionState(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


@dataclass(frozen=True)
class DeclarativeJobSpec:
    job_id: str
    project_id: int
    pool_name: str
    dispatch_key: str  # idempotency key across restarts
    workload_type: str
    image: str
    command: tuple[str, ...] = ()
    gpu_count: int = 1
    cpu_cores: float = 4.0
    ram_mb: int = 8192
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class ExecutionHandle:
    dispatch_key: str
    job_id: str
    backend_kind: BackendKind
    external_ref: str
    state: ExecutionState
    device_scheduler: str  # "xgpu_device_lease" | "kubernetes"
    pod_name: str | None = None
    node_name: str | None = None
    artifacts: list[str] = field(default_factory=list)


class ExecutionBackend(Protocol):
    """Core ExecutionBackend port supporting Docker Agent, Kubernetes Connector, and future Slurm adapters (Z01)."""

    @property
    def backend_kind(self) -> BackendKind: ...
    def submit(self, spec: DeclarativeJobSpec) -> tuple[ExecutionHandle, bool]: ...
    def cancel(self, dispatch_key: str) -> ExecutionHandle: ...
    def reconcile_status(self, dispatch_key: str) -> ExecutionHandle: ...
    def fetch_logs(self, dispatch_key: str) -> list[str]: ...
    def list_artifacts(self, dispatch_key: str) -> list[str]: ...


class PoolBackendRegistry:
    """Routes each ComputePool to exactly ONE ExecutionBackend authority and prevents GPU double-scheduling (Z01)."""

    def __init__(self) -> None:
        self._pool_backends: dict[str, ExecutionBackend] = {}
        self._node_authority: dict[str, BackendKind] = {}

    def bind_pool(self, pool_name: str, backend: ExecutionBackend, *, node_ids: tuple[str, ...] = ()) -> None:
        existing = self._pool_backends.get(pool_name)
        if existing is not None and existing.backend_kind != backend.backend_kind:
            raise DeviceAuthorityConflictError(
                f"Pool {pool_name!r} is already bound to {existing.backend_kind.value}, "
                f"cannot rebind to {backend.backend_kind.value}"
            )
        for nid in node_ids:
            owner = self._node_authority.get(nid)
            if owner is not None and owner != backend.backend_kind:
                raise DeviceAuthorityConflictError(
                    f"Node {nid!r} GPU authority is {owner.value}; {backend.backend_kind.value} cannot compete for it"
                )
        self._pool_backends[pool_name] = backend
        for nid in node_ids:
            self._node_authority[nid] = backend.backend_kind

    def resolve(self, pool_name: str) -> ExecutionBackend:
        backend = self._pool_backends.get(pool_name)
        if backend is None:
            raise KeyError(f"No ExecutionBackend bound for pool {pool_name!r}")
        return backend

    def submit_declarative(self, spec: DeclarativeJobSpec) -> tuple[ExecutionHandle, bool]:
        backend = self.resolve(spec.pool_name)
        return backend.submit(spec)

    def to_summary(self) -> dict[str, Any]:
        return {
            "pools": {pool: b.backend_kind.value for pool, b in self._pool_backends.items()},
            "nodes": {nid: kind.value for nid, kind in self._node_authority.items()},
        }
