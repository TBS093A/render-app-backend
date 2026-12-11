from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.models import ServerStatus, ServerType, WorkerType
from xgpu.identity.models import UserRole
from xgpu.scheduling.selectors import PoolAccessPolicy, PoolWorkloadKind, TaintEffect


class TaintSchema(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    value: str | None = Field(default=None, max_length=255)
    effect: TaintEffect = TaintEffect.NO_SCHEDULE


class TolerationSchema(BaseModel):
    key: str = Field(default="", max_length=128)
    operator: Literal["Equal", "Exists"] = "Equal"
    value: str | None = Field(default=None, max_length=255)
    effect: TaintEffect | None = None


class ComputePoolCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    description: str | None = Field(default=None, max_length=500)
    workload_kind: PoolWorkloadKind = PoolWorkloadKind.GENERAL
    region: str = Field(default="default", min_length=1, max_length=64)
    labels: dict[str, str] = Field(default_factory=dict)
    taints: list[TaintSchema] = Field(default_factory=list)
    access_policy: PoolAccessPolicy = PoolAccessPolicy.OPEN


class ComputePoolUpdateSchema(BaseModel):
    description: str | None = Field(default=None, max_length=500)
    workload_kind: PoolWorkloadKind | None = None
    region: str | None = Field(default=None, min_length=1, max_length=64)
    labels: dict[str, str] | None = None
    taints: list[TaintSchema] | None = None
    access_policy: PoolAccessPolicy | None = None


class ComputePoolAccessCreateSchema(BaseModel):
    user_id: int | None = None
    role: UserRole | None = None
    allow_submit: bool = True


class ComputePoolAccessSchema(BaseModel):
    id: int
    pool_id: int
    user_id: int | None = None
    role: UserRole | None = None
    allow_submit: bool
    created_at: datetime

    model_config = {"from_attributes": True}


class ComputePoolResponseSchema(BaseModel):
    id: int
    name: str
    description: str | None = None
    owner_id: int | None = None
    workload_kind: PoolWorkloadKind
    region: str
    labels: dict[str, str] | None = None
    taints: list[dict] | None = None
    access_policy: PoolAccessPolicy
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class ServerCreateSchema(BaseModel):
    name: str
    type: ServerType
    worker_type: WorkerType | None = None
    description: str
    is_shared: bool = False
    tasks_limit: int = 1
    pool_id: int | None = None
    region: str | None = Field(default=None, max_length=64)
    labels: dict[str, str] | None = None
    taints: list[TaintSchema] | None = None


class ServerUpdateSchema(BaseModel):
    name: str | None = None
    type: ServerType | None = None
    description: str | None = None
    is_shared: bool | None = None
    tasks_limit: int | None = None
    pool_id: int | None = None
    region: str | None = Field(default=None, max_length=64)
    labels: dict[str, str] | None = None
    taints: list[TaintSchema] | None = None


class ActiveWorkloadSchema(BaseModel):
    """An attempt the node holds now (assigned, running or checkpointing)."""

    attempt_id: int
    job_id: str
    task_index: int
    workload_type: str
    status: str
    progress: float = 0.0
    allocated_gpu_uuids: list[str] = Field(default_factory=list)
    allocated_cpu_cores: float = 0.0
    allocated_ram_mb: int = 0


class ServerResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    gpu: list | dict | None
    cpu: dict | None
    ram: str | None = "0"
    type: ServerType
    worker_type: WorkerType | None
    description: str
    status: ServerStatus
    lifecycle_state: NodeLifecycleState = NodeLifecycleState.SCHEDULABLE
    lifecycle_reason: str | None = None
    lifecycle_updated_at: datetime | None = None
    drain_deadline_at: datetime | None = None
    is_shared: bool
    tasks_limit: int
    site: str
    region: str | None = None
    pool_id: int | None = None
    pool_name: str | None = None
    labels: dict | None = None
    taints: list[dict] | None = None
    capabilities: list[str] | None = None
    last_heartbeat_at: datetime | None = None
    agent_version: str | None = None
    agent_runner: str | None = None
    # live: the agent's latest heartbeat sample (cpu_percent, ram_percent, gpus[] with
    # utilization, memory_used, temperature_c) and the attempts the node holds now
    last_metrics: dict | None = None
    active_workloads: list[ActiveWorkloadSchema] = Field(default_factory=list)
    # result verification record: checks of this node's output on other nodes
    checks_passed: int = 0
    checks_failed: int = 0
    reputation: float = 0.5
    external_plugin_id: str | None = None
    external_uid: str | None = None
    external_resource_version: str | None = None
    management_mode: str = "execution"
    last_observed_at: datetime | None = None

    model_config = {"from_attributes": True}


class ServerWithTokenSchema(ServerResponseSchema):
    """Returned only when a token is issued (creation, rotation): the one time it is visible."""

    token: str


class NodeLifecycleReasonSchema(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class NodeDrainRequestSchema(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    grace_seconds: int = Field(default=60, ge=0, le=3600)


class NodeQuarantineRequestSchema(BaseModel):
    reason: str = Field(min_length=1, max_length=500)
    drain_active: bool = True
    grace_seconds: int = Field(default=60, ge=0, le=3600)


class NodeUnquarantineRequestSchema(BaseModel):
    reason: str | None = Field(default=None, max_length=500)
    schedulable: bool = False
