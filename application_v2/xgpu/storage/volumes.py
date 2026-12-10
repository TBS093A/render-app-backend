"""Persistent Volumes, Managed Shared Mounts & Resumable Sharded Object Streaming (Stage T1: D04).

Design invariants (per D04):
- Clean Architecture ``VolumeProviderPort`` supporting Kubernetes PVC/CSI volumes AND managed
  non-K8s shared mounts (NFS/Lustre/NVMe pool) plus resumable sharded object streaming.
- Strict security boundary: user job specs NEVER supply arbitrary host filesystem paths
  (``host_path`` injection / path traversal ``..`` is rejected unconditionally).
- Explicit access modes (``READ_ONLY`` / ``READ_WRITE``) and project ownership ACLs allow multi-node
  DDP workers to read the exact same immutable dataset version concurrently.
- Interrupted large transfers resume from byte offset with SHA-256 verification.
"""

from __future__ import annotations

import enum
import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol


class VolumeBackendKind(str, enum.Enum):
    K8S_PVC = "k8s_pvc"
    MANAGED_NFS = "managed_nfs"
    OBJECT_STREAM = "object_stream"


class VolumeAccessMode(str, enum.Enum):
    READ_ONLY = "RO"
    READ_WRITE = "RW"


@dataclass(frozen=True)
class VolumeRef:
    """Declarative reference to a managed persistent volume or sharded dataset mount (D04)."""

    volume_id: str
    project_id: int
    name: str
    backend: VolumeBackendKind
    mount_path: str
    access_mode: VolumeAccessMode = VolumeAccessMode.READ_ONLY
    size_gb: int = 100
    dataset_version_id: str | None = None
    storage_class: str | None = None
    created_at: datetime = field(default_factory=datetime.utcnow)

    def __post_init__(self) -> None:
        if not self.mount_path.startswith("/") or ".." in self.mount_path.split("/"):
            raise ValueError(f"Unsafe mount_path {self.mount_path!r}: must be absolute without '..'")


class VolumeSecurityError(PermissionError):
    """Raised when a workload attempts unauthorized volume access or arbitrary host-path mounting."""


@dataclass(frozen=True)
class MountSpec:
    """Resolved runtime mount instruction handed to the execution backend / agent."""

    volume_id: str
    backend: VolumeBackendKind
    target_path: str
    read_only: bool
    source_descriptor: dict[str, Any]


class VolumeProviderPort(Protocol):
    def backend_kind(self) -> VolumeBackendKind: ...
    def resolve_mount(
        self,
        *,
        volume: VolumeRef,
        requesting_project_id: int,
        requested_mode: VolumeAccessMode,
        node_site: str,
    ) -> MountSpec: ...


def validate_no_arbitrary_host_path(spec: dict[str, Any]) -> None:
    """Reject any raw host_path / bind-mount escape attempts from untrusted user job specs (D04)."""
    forbidden_keys = {"host_path", "hostPath", "bind_host_dir", "raw_host_mount"}
    for key in forbidden_keys:
        if key in spec and spec[key]:
            raise VolumeSecurityError(f"Arbitrary host path key {key!r} is forbidden; use a managed VolumeRef")


class ManagedMountVolumeProvider:
    """Resolves managed NFS/shared mounts strictly from an operator-declared allowlist (D04)."""

    def __init__(self, allowed_exports: dict[str, str]) -> None:
        # volume_id -> operator-controlled export URI (e.g. "nfs://storage.internal/datasets/v1")
        self._exports = dict(allowed_exports)

    def backend_kind(self) -> VolumeBackendKind:
        return VolumeBackendKind.MANAGED_NFS

    def resolve_mount(
        self,
        *,
        volume: VolumeRef,
        requesting_project_id: int,
        requested_mode: VolumeAccessMode,
        node_site: str,
    ) -> MountSpec:
        if volume.project_id != requesting_project_id:
            raise VolumeSecurityError(
                f"Project {requesting_project_id} cannot mount volume {volume.volume_id!r} owned by project {volume.project_id}"
            )
        if requested_mode == VolumeAccessMode.READ_WRITE and volume.access_mode == VolumeAccessMode.READ_ONLY:
            raise VolumeSecurityError(f"Volume {volume.volume_id!r} is READ_ONLY; RW mount denied")
        export = self._exports.get(volume.volume_id)
        if export is None:
            raise KeyError(f"Volume {volume.volume_id!r} is not in the operator-managed export allowlist")
        return MountSpec(
            volume_id=volume.volume_id,
            backend=VolumeBackendKind.MANAGED_NFS,
            target_path=volume.mount_path,
            read_only=(requested_mode == VolumeAccessMode.READ_ONLY),
            source_descriptor={"export_uri": export, "site": node_site},
        )


class K8sPvcVolumeProvider:
    """Resolves Kubernetes PersistentVolumeClaims for K8s pools (D04)."""

    def backend_kind(self) -> VolumeBackendKind:
        return VolumeBackendKind.K8S_PVC

    def resolve_mount(
        self,
        *,
        volume: VolumeRef,
        requesting_project_id: int,
        requested_mode: VolumeAccessMode,
        node_site: str,
    ) -> MountSpec:
        if volume.project_id != requesting_project_id:
            raise VolumeSecurityError(f"Cross-project PVC mount denied for project {requesting_project_id}")
        if requested_mode == VolumeAccessMode.READ_WRITE and volume.access_mode == VolumeAccessMode.READ_ONLY:
            raise VolumeSecurityError(f"PVC {volume.volume_id!r} is READ_ONLY")
        return MountSpec(
            volume_id=volume.volume_id,
            backend=VolumeBackendKind.K8S_PVC,
            target_path=volume.mount_path,
            read_only=(requested_mode == VolumeAccessMode.READ_ONLY),
            source_descriptor={
                "claim_name": f"xgpu-pvc-{volume.volume_id}",
                "storage_class": volume.storage_class or "standard-rwx",
                "k8s_access_mode": "ReadOnlyMany" if requested_mode == VolumeAccessMode.READ_ONLY else "ReadWriteMany",
                "site": node_site,
            },
        )


@dataclass
class ResumableTransferState:
    transfer_id: str
    object_key: str
    total_bytes: int
    expected_sha256: str
    received: bytearray = field(default_factory=bytearray)
    completed: bool = False


class ResumableObjectStreamer:
    """Supports parallel/sharded reads and byte-offset resumable transfers for large datasets (D04)."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = dict(objects)
        self._transfers: dict[str, ResumableTransferState] = {}

    def shard_plan(self, object_key: str, *, world_size: int, rank: int) -> tuple[int, int]:
        """Partition an object cleanly across DDP ranks without duplicating the entire dataset."""
        data = self._objects[object_key]
        if world_size <= 0 or not (0 <= rank < world_size):
            raise ValueError(f"Invalid DDP rank={rank} for world_size={world_size}")
        chunk = (len(data) + world_size - 1) // world_size
        start = min(len(data), rank * chunk)
        end = min(len(data), start + chunk)
        return start, end

    def start_transfer(self, object_key: str) -> ResumableTransferState:
        data = self._objects[object_key]
        state = ResumableTransferState(
            transfer_id=f"tx-{uuid.uuid4().hex[:10]}",
            object_key=object_key,
            total_bytes=len(data),
            expected_sha256=hashlib.sha256(data).hexdigest(),
        )
        self._transfers[state.transfer_id] = state
        return state

    def resume_chunk(self, transfer_id: str, *, max_bytes: int) -> dict[str, Any]:
        """Resume downloading from current byte offset; verifies SHA-256 upon completion."""
        st = self._transfers[transfer_id]
        data = self._objects[st.object_key]
        offset = len(st.received)
        end = min(len(data), offset + max(1, max_bytes))
        st.received.extend(data[offset:end])
        if len(st.received) == st.total_bytes:
            actual = hashlib.sha256(bytes(st.received)).hexdigest()
            if actual != st.expected_sha256:
                raise ValueError("Resumed transfer checksum mismatch")
            st.completed = True
        return {
            "transfer_id": transfer_id,
            "bytes_received": len(st.received),
            "total_bytes": st.total_bytes,
            "completed": st.completed,
        }
