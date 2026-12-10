"""Concrete ExecutionBackend Adapters: Docker Agent and Kubernetes Connector (Stage E5: Z01)."""

from __future__ import annotations

import uuid

from xgpu.execution.ports import (
    BackendKind,
    DeclarativeJobSpec,
    ExecutionHandle,
    ExecutionState,
)


class DockerAgentExecutionAdapter:
    """Adapter dispatching declarative jobs onto XGPU Docker Agent nodes using XGPU DeviceLease authority."""

    def __init__(self, *, default_node: str = "docker-node-01") -> None:
        self._default_node = default_node
        self._handles: dict[str, ExecutionHandle] = {}
        self._logs: dict[str, list[str]] = {}

    @property
    def backend_kind(self) -> BackendKind:
        return BackendKind.DOCKER_AGENT

    def submit(self, spec: DeclarativeJobSpec) -> tuple[ExecutionHandle, bool]:
        if spec.dispatch_key in self._handles:
            return self._handles[spec.dispatch_key], False
        handle = ExecutionHandle(
            dispatch_key=spec.dispatch_key,
            job_id=spec.job_id,
            backend_kind=self.backend_kind,
            external_ref=f"docker-attempt-{uuid.uuid4().hex[:8]}",
            state=ExecutionState.RUNNING,
            device_scheduler="xgpu_device_lease",
            node_name=self._default_node,
            artifacts=[f"s3://xgpu/jobs/{spec.job_id}/output.bin"],
        )
        self._handles[spec.dispatch_key] = handle
        self._logs[spec.dispatch_key] = [f"[docker-agent] started {spec.workload_type} ({spec.image})"]
        return handle, True

    def cancel(self, dispatch_key: str) -> ExecutionHandle:
        handle = self._require(dispatch_key)
        handle.state = ExecutionState.CANCELED
        self._logs[dispatch_key].append("[docker-agent] canceled by control plane")
        return handle

    def reconcile_status(self, dispatch_key: str) -> ExecutionHandle:
        return self._require(dispatch_key)

    def fetch_logs(self, dispatch_key: str) -> list[str]:
        self._require(dispatch_key)
        return list(self._logs.get(dispatch_key, []))

    def list_artifacts(self, dispatch_key: str) -> list[str]:
        return list(self._require(dispatch_key).artifacts)

    def _require(self, dispatch_key: str) -> ExecutionHandle:
        h = self._handles.get(dispatch_key)
        if h is None:
            raise KeyError(f"Unknown Docker dispatch_key {dispatch_key!r}")
        return h


class KubernetesConnectorExecutionAdapter:
    """Adapter delegating declarative job & GPU execution to a connected Kubernetes cluster (Z01 + INF06)."""

    def __init__(self, *, cluster_uid: str, namespace: str = "xgpu-workloads") -> None:
        self.cluster_uid = cluster_uid
        self.namespace = namespace
        self._handles: dict[str, ExecutionHandle] = {}
        self._logs: dict[str, list[str]] = {}
        self.restart_count = 0

    @property
    def backend_kind(self) -> BackendKind:
        return BackendKind.KUBERNETES_CONNECTOR

    def submit(self, spec: DeclarativeJobSpec) -> tuple[ExecutionHandle, bool]:
        if spec.dispatch_key in self._handles:
            return self._handles[spec.dispatch_key], False
        pod_name = f"xgpu-{spec.job_id[:8]}-{uuid.uuid4().hex[:4]}"
        handle = ExecutionHandle(
            dispatch_key=spec.dispatch_key,
            job_id=spec.job_id,
            backend_kind=self.backend_kind,
            external_ref=f"k8s://{self.cluster_uid}/{self.namespace}/{pod_name}",
            state=ExecutionState.RUNNING,
            device_scheduler="kubernetes",  # GPU allocation strictly delegated to Kubernetes!
            pod_name=pod_name,
            node_name=f"{self.cluster_uid}-gpu-worker-0",
            artifacts=[f"s3://xgpu/jobs/{spec.job_id}/output.bin"],
        )
        self._handles[spec.dispatch_key] = handle
        self._logs[spec.dispatch_key] = [
            f"[k8s-connector] scheduled pod {self.namespace}/{pod_name} (gpus={spec.gpu_count} via kubernetes)"
        ]
        return handle, True

    def simulate_connector_restart(self) -> None:
        """Connector reconnects cleanly keeping existing K8s Job/Pod identity intact (Z01)."""
        self.restart_count += 1

    def mark_pod_status(self, dispatch_key: str, state: ExecutionState) -> ExecutionHandle:
        handle = self._require(dispatch_key)
        handle.state = state
        self._logs[dispatch_key].append(f"[k8s-connector] pod status observed: {state.value}")
        return handle

    def cancel(self, dispatch_key: str) -> ExecutionHandle:
        handle = self._require(dispatch_key)
        handle.state = ExecutionState.CANCELED
        self._logs[dispatch_key].append(f"[k8s-connector] deleted K8s Job for {handle.pod_name}")
        return handle

    def reconcile_status(self, dispatch_key: str) -> ExecutionHandle:
        return self._require(dispatch_key)

    def fetch_logs(self, dispatch_key: str) -> list[str]:
        self._require(dispatch_key)
        return list(self._logs.get(dispatch_key, []))

    def list_artifacts(self, dispatch_key: str) -> list[str]:
        return list(self._require(dispatch_key).artifacts)

    def _require(self, dispatch_key: str) -> ExecutionHandle:
        h = self._handles.get(dispatch_key)
        if h is None:
            raise KeyError(f"Unknown K8s dispatch_key {dispatch_key!r}")
        return h
