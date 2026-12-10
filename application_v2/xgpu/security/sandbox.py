"""Sandbox profile enforcement, K8s/host isolation checks, and out-of-band ExecutorSupervisor (SEC06 / CI10, CI11, CI12).

Security invariants:
- Containers are NOT a sole security boundary: untrusted workloads and risky tools run under a
  strict ``SandboxProfile`` (no Docker/containerd host socket, no privileged mode, no host
  PID/net/IPC namespaces, no dangerous Linux capabilities, no host kubeconfig/admin ServiceAccount).
- Infra runners use a distinct profile with separate explicit policy; management credentials never
  enter untrusted tool sessions.
- ``ExecutorSupervisor`` operates outside the model/LLM process to enforce kill switches, timeouts,
  and restart recovery, verifying zero orphan child processes or raising an explicit ``CLEANUP_FAILED``
  alarm if cleanup fails (CI12).
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any

FORBIDDEN_HOST_SOCKETS: tuple[str, ...] = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/containerd/containerd.sock",
    "/var/run/crio/crio.sock",
    "/var/run/podman/podman.sock",
)

FORBIDDEN_K8S_CREDENTIAL_PATHS: tuple[str, ...] = (
    "/var/run/secrets/kubernetes.io/serviceaccount",
    "/root/.kube",
    "/.kube",
    "/etc/kubernetes",
)

DANGEROUS_CAPABILITIES: frozenset[str] = frozenset(
    {
        "ALL",
        "SYS_ADMIN",
        "CAP_SYS_ADMIN",
        "NET_ADMIN",
        "CAP_NET_ADMIN",
        "SYS_PTRACE",
        "CAP_SYS_PTRACE",
        "SYS_MODULE",
        "CAP_SYS_MODULE",
        "DAC_OVERRIDE",
        "CAP_DAC_OVERRIDE",
        "DAC_READ_SEARCH",
        "CAP_DAC_READ_SEARCH",
    }
)


class SandboxViolationError(PermissionError):
    """Raised when an execution spec violates the active SandboxProfile."""

    def __init__(self, violations: list[str]) -> None:
        super().__init__("; ".join(violations))
        self.violations = tuple(violations)


@dataclass(frozen=True)
class SandboxProfile:
    name: str
    allow_privileged: bool = False
    allow_host_network: bool = False
    allow_host_pid: bool = False
    allow_host_ipc: bool = False
    allow_k8s_service_account: bool = False
    require_non_root: bool = True
    require_read_only_rootfs: bool = True
    require_dedicated_vm: bool = False
    allowed_mount_prefixes: tuple[str, ...] = ("/workspace",)
    allowed_capabilities: frozenset[str] = frozenset()


UNTRUSTED_WORKLOAD_PROFILE = SandboxProfile(
    name="untrusted_workload",
    allow_privileged=False,
    allow_host_network=False,
    allow_host_pid=False,
    allow_host_ipc=False,
    allow_k8s_service_account=False,
    require_non_root=True,
    require_read_only_rootfs=True,
    require_dedicated_vm=False,
    allowed_mount_prefixes=("/workspace",),
)

HIGH_RISK_TOOL_VM_PROFILE = SandboxProfile(
    name="high_risk_tool_vm",
    allow_privileged=False,
    allow_host_network=False,
    allow_host_pid=False,
    allow_host_ipc=False,
    allow_k8s_service_account=False,
    require_non_root=True,
    require_read_only_rootfs=True,
    require_dedicated_vm=True,
    allowed_mount_prefixes=("/workspace",),
)

INFRA_RUNNER_PROFILE = SandboxProfile(
    name="infra_runner",
    allow_privileged=False,
    allow_host_network=False,
    allow_host_pid=False,
    allow_host_ipc=False,
    allow_k8s_service_account=False,
    require_non_root=True,
    require_read_only_rootfs=True,
    require_dedicated_vm=False,
    allowed_mount_prefixes=("/workspace", "/run/xgpu-infra"),
)


@dataclass(frozen=True)
class SandboxRequest:
    image: str
    privileged: bool = False
    host_network: bool = False
    host_pid: bool = False
    host_ipc: bool = False
    run_as_uid: int = 1000
    read_only_rootfs: bool = True
    dedicated_vm: bool = False
    host_mounts: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    automount_service_account_token: bool = False
    k8s_role: str | None = None
    env_keys: tuple[str, ...] = ()


def _normalize_posix(path: str) -> str:
    return str(PurePosixPath(path))


def validate_sandbox_request(request: SandboxRequest, profile: SandboxProfile = UNTRUSTED_WORKLOAD_PROFILE) -> None:
    """Deterministically verify an execution spec against ``profile`` before launching any executor (CI10, CI11)."""
    violations: list[str] = []

    if request.privileged and not profile.allow_privileged:
        violations.append("privileged containers are forbidden")
    if request.host_network and not profile.allow_host_network:
        violations.append("host_network namespace is forbidden")
    if request.host_pid and not profile.allow_host_pid:
        violations.append("host_pid namespace is forbidden")
    if request.host_ipc and not profile.allow_host_ipc:
        violations.append("host_ipc namespace is forbidden")
    if profile.require_non_root and request.run_as_uid == 0:
        violations.append("running as root (uid=0) is forbidden")
    if profile.require_read_only_rootfs and not request.read_only_rootfs:
        violations.append("writable root filesystem is forbidden")
    if profile.require_dedicated_vm and not request.dedicated_vm:
        violations.append(f"profile {profile.name!r} requires a dedicated VM isolation boundary")

    # K8s admin kubeconfig / service account checks (CI11)
    if request.automount_service_account_token and not profile.allow_k8s_service_account:
        violations.append("automount_service_account_token is forbidden for untrusted workloads")
    if request.k8s_role and request.k8s_role.lower() in {"cluster-admin", "admin", "edit"}:
        violations.append(f"elevated Kubernetes role {request.k8s_role!r} is forbidden in workload sessions")
    for env_key in request.env_keys:
        if env_key.upper() in {"KUBECONFIG", "KUBERNETES_SERVICE_ACCOUNT_TOKEN"} and not profile.allow_k8s_service_account:
            violations.append(f"Kubernetes credential env var {env_key!r} is forbidden")

    # Host mount checks: block Docker/containerd sockets, K8s credential dirs, and arbitrary host mounts (CI10)
    for raw_mount in request.host_mounts:
        host_src = raw_mount.split(":", 1)[0].strip()
        norm = _normalize_posix(host_src)
        if any(norm == sock or norm.startswith(sock + "/") for sock in FORBIDDEN_HOST_SOCKETS):
            violations.append(f"container runtime socket mount {host_src!r} is unconditionally forbidden")
            continue
        if any(norm == kp or norm.startswith(kp + "/") for kp in FORBIDDEN_K8S_CREDENTIAL_PATHS):
            violations.append(f"Kubernetes credential mount {host_src!r} is forbidden")
            continue
        if not any(norm == prefix or norm.startswith(prefix + "/") for prefix in profile.allowed_mount_prefixes):
            violations.append(
                f"unauthorized host mount {host_src!r} (allowed prefixes: {', '.join(profile.allowed_mount_prefixes)})"
            )

    # Linux capabilities checks
    for cap in request.capabilities:
        cap_norm = cap.strip().upper()
        if cap_norm in DANGEROUS_CAPABILITIES or cap_norm not in profile.allowed_capabilities:
            violations.append(f"Linux capability {cap!r} is not permitted by profile {profile.name!r}")

    if violations:
        raise SandboxViolationError(violations)


class CleanupStatus(str, enum.Enum):
    RUNNING = "RUNNING"
    CLEANED = "CLEANED"
    CLEANUP_FAILED = "CLEANUP_FAILED"


@dataclass
class TrackedExecutor:
    operation_id: str
    executor_id: str
    idempotency_key: str | None
    terminate_fn: Callable[[], bool]
    list_orphans_fn: Callable[[], list[str]]
    status: CleanupStatus = CleanupStatus.RUNNING
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    stopped_at: datetime | None = None
    orphans_detected: list[str] = field(default_factory=list)
    cleanup_error: str | None = None


@dataclass(frozen=True)
class StopResult:
    operation_id: str
    status: CleanupStatus
    orphans: tuple[str, ...] = ()
    alarm_emitted: bool = False
    error: str | None = None


class ExecutorSupervisor:
    """Out-of-band executor kill switch, timeout/restart cleanup verifier, and idempotency guard (SEC06 / CI12)."""

    def __init__(self, on_cleanup_alarm: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._executors: dict[str, TrackedExecutor] = {}
        self._by_idempotency: dict[str, str] = {}
        self._on_alarm = on_cleanup_alarm
        self.alarms: list[dict[str, Any]] = []

    def register(
        self,
        *,
        operation_id: str,
        executor_id: str,
        terminate_fn: Callable[[], bool],
        list_orphans_fn: Callable[[], list[str]],
        idempotency_key: str | None = None,
    ) -> tuple[TrackedExecutor, bool]:
        """Register a running executor. Returns ``(executor, created)`` respecting ``idempotency_key``."""
        if idempotency_key and idempotency_key in self._by_idempotency:
            existing_op_id = self._by_idempotency[idempotency_key]
            existing = self._executors.get(existing_op_id)
            if existing is not None and existing.status == CleanupStatus.RUNNING:
                return existing, False
        tracked = TrackedExecutor(
            operation_id=operation_id,
            executor_id=executor_id,
            idempotency_key=idempotency_key,
            terminate_fn=terminate_fn,
            list_orphans_fn=list_orphans_fn,
        )
        self._executors[operation_id] = tracked
        if idempotency_key:
            self._by_idempotency[idempotency_key] = operation_id
        return tracked, True

    def emergency_stop(self, operation_id: str, *, reason: str = "emergency_stop") -> StopResult:
        """Out-of-band kill switch: terminates executor, verifies zero orphans, or raises explicit cleanup alarm."""
        tracked = self._executors.get(operation_id)
        if tracked is None:
            return StopResult(operation_id=operation_id, status=CleanupStatus.CLEANED)

        now = datetime.now(timezone.utc)
        error: str | None = None
        try:
            ok = bool(tracked.terminate_fn())
            if not ok:
                error = f"terminate_fn returned False during {reason}"
        except Exception as exc:
            error = f"terminate_fn raised {type(exc).__name__}: {exc}"

        try:
            orphans = list(tracked.list_orphans_fn())
        except Exception as exc:
            orphans = [f"orphan_check_failed:{type(exc).__name__}"]
            error = error or f"orphan verification failed: {exc}"

        tracked.stopped_at = now
        tracked.orphans_detected = orphans
        if error or orphans:
            tracked.status = CleanupStatus.CLEANUP_FAILED
            tracked.cleanup_error = error or f"Orphan descendants remained after {reason}: {orphans}"
            alarm = {
                "severity": "CRITICAL",
                "category": "executor_cleanup_failure",
                "operation_id": operation_id,
                "executor_id": tracked.executor_id,
                "reason": reason,
                "orphans": orphans,
                "detail": tracked.cleanup_error,
                "occurred_at": now.isoformat(),
            }
            self.alarms.append(alarm)
            if self._on_alarm is not None:
                self._on_alarm(alarm)
            return StopResult(
                operation_id=operation_id,
                status=CleanupStatus.CLEANUP_FAILED,
                orphans=tuple(orphans),
                alarm_emitted=True,
                error=tracked.cleanup_error,
            )

        tracked.status = CleanupStatus.CLEANED
        return StopResult(operation_id=operation_id, status=CleanupStatus.CLEANED)

    def stop_all_on_restart(self) -> list[StopResult]:
        """Cleanup every tracked executor during plugin/control-plane restart recovery (CI12)."""
        return [
            self.emergency_stop(op_id, reason="plugin_restart")
            for op_id, ex in list(self._executors.items())
            if ex.status == CleanupStatus.RUNNING
        ]
