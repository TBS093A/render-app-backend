"""ExecutionBackend Ports & Adapters for Docker Agent and Kubernetes Connector pools (Stage E5: Z01)."""

from xgpu.execution.adapters import DockerAgentExecutionAdapter, KubernetesConnectorExecutionAdapter
from xgpu.execution.ports import (
    BackendKind,
    DeclarativeJobSpec,
    DeviceAuthorityConflictError,
    ExecutionBackend,
    ExecutionHandle,
    ExecutionState,
    PoolBackendRegistry,
)

__all__ = [
    "BackendKind",
    "DeclarativeJobSpec",
    "DeviceAuthorityConflictError",
    "DockerAgentExecutionAdapter",
    "ExecutionBackend",
    "ExecutionHandle",
    "ExecutionState",
    "KubernetesConnectorExecutionAdapter",
    "PoolBackendRegistry",
]
