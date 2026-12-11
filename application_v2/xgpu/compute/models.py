import enum
from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, Enum, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship

from xgpu.auth.tokens import hash_token, new_secret
from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.db import Base
from xgpu.identity.models import UserRole
from xgpu.scheduling.selectors import PoolAccessPolicy, PoolWorkloadKind, Taint, parse_taints


class ServerType(str, enum.Enum):
    AI = "AI"
    RENDER = "RENDER"


class ServerStatus(str, enum.Enum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"


class WorkerType(str, enum.Enum):
    MASTER = "MASTER"
    SLAVE = "SLAVE"


def reputation(passed: int, failed: int) -> float:
    return (passed + 1) / (passed + failed + 2)


class ComputePool(Base):
    """Logical pool of compute nodes with its own labels, taints, region and access policy (S03).

    Independent of legacy ACLGroup: jobs target pools declaratively via ``PlacementConstraints``
    and never cross into another pool without an explicit ``fallback_pools`` declaration.
    """

    __tablename__ = "compute_pools"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), unique=True, index=True, nullable=False)
    description = Column(String(500), nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    workload_kind = Column(
        Enum(PoolWorkloadKind, name="pool_workload_kind"),
        nullable=False,
        default=PoolWorkloadKind.GENERAL,
        server_default=PoolWorkloadKind.GENERAL.name,
    )
    region = Column(String(64), nullable=False, default="default", server_default="default")
    labels = Column(JSON, nullable=True)  # dict[str, str] inherited by nodes in this pool
    taints = Column(JSON, nullable=True)  # list[{"key", "value", "effect"}]
    access_policy = Column(
        Enum(PoolAccessPolicy, name="pool_access_policy"),
        nullable=False,
        default=PoolAccessPolicy.OPEN,
        server_default=PoolAccessPolicy.OPEN.name,
    )
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    servers = relationship("Server", back_populates="pool")
    access_rules = relationship("ComputePoolAccess", back_populates="pool", cascade="all, delete-orphan")


class ComputePoolAccess(Base):
    """Access grant on a RESTRICTED ComputePool (by specific user_id or UserRole, S03)."""

    __tablename__ = "compute_pool_access"
    id = Column(Integer, primary_key=True)
    pool_id = Column(Integer, ForeignKey("compute_pools.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    role = Column(Enum(UserRole), nullable=True)
    allow_submit = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    pool = relationship("ComputePool", back_populates="access_rules")

    __table_args__ = (
        UniqueConstraint("pool_id", "user_id", name="uq_pool_access_pool_user"),
        UniqueConstraint("pool_id", "role", name="uq_pool_access_pool_role"),
    )


class Server(Base):
    """A compute node registered by a user.

    Its agent authenticates with a bearer token that is shown once (on creation or rotation) and
    stored only as a hash.
    """

    __tablename__ = "servers"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    gpu = Column(JSON, nullable=True)  # list of {"name": str, "memory": MB} reported by the agent
    cpu = Column(JSON, nullable=True)
    ram = Column(String)
    type = Column(Enum(ServerType))
    worker_type = Column(Enum(WorkerType), nullable=True)
    description = Column(String)
    status = Column(Enum(ServerStatus), default=ServerStatus.OFFLINE)
    lifecycle_state = Column(
        Enum(NodeLifecycleState, name="node_lifecycle_state"),
        nullable=False,
        default=NodeLifecycleState.SCHEDULABLE,
        server_default=NodeLifecycleState.SCHEDULABLE.name,
        index=True,
    )
    lifecycle_reason = Column(String(500), nullable=True)
    lifecycle_updated_at = Column(DateTime, nullable=True)
    drain_deadline_at = Column(DateTime, nullable=True)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    is_shared = Column(Boolean, default=False)
    tasks_limit = Column(Integer, default=1)

    # Scheduling metadata (reported by the agent through PUT /agent/v1/self or configured on pool)
    site = Column(String, nullable=False, default="default", server_default="default")
    region = Column(String(64), nullable=True)
    pool_id = Column(Integer, ForeignKey("compute_pools.id", ondelete="SET NULL"), nullable=True, index=True)
    labels = Column(JSON, nullable=True)
    taints = Column(JSON, nullable=True)  # node-level taints combined with pool taints (S03)
    capabilities = Column(JSON, nullable=True)  # workload type names this node can run
    # Where the other nodes of its site reach it (e.g. its WireGuard overlay IP): gangs need one
    address = Column(String(255), nullable=True)
    last_heartbeat_at = Column(DateTime, nullable=True, index=True)
    last_metrics = Column(JSON, nullable=True)
    # What the node's agent reported on registration: its build version and runner (docker | native)
    agent_version = Column(String(64), nullable=True)
    agent_runner = Column(String(16), nullable=True)

    # Result verification: checks of this node's output that agreed / disagreed with another node.
    checks_passed = Column(Integer, nullable=False, default=0, server_default="0")
    checks_failed = Column(Integer, nullable=False, default=0, server_default="0")

    # External infrastructure plugin provenance (INF01, ADR A05/A07)
    external_plugin_id = Column(String(64), nullable=True)
    external_uid = Column(String(128), nullable=True)
    external_resource_version = Column(String(64), nullable=True)
    management_mode = Column(String(32), nullable=False, default="execution", server_default="execution")
    last_observed_at = Column(DateTime, nullable=True)

    user = relationship("User", back_populates="servers")
    pool = relationship("ComputePool", back_populates="servers")

    @property
    def pool_name(self) -> str | None:
        return self.pool.name if self.pool is not None else None

    @property
    def effective_region(self) -> str:
        if self.region:
            return self.region
        if self.pool is not None and self.pool.region:
            return self.pool.region
        return "default"

    @property
    def effective_labels(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        if self.pool is not None and isinstance(self.pool.labels, dict):
            merged.update({str(k): str(v) for k, v in self.pool.labels.items()})
        if isinstance(self.labels, dict):
            merged.update({str(k): str(v) for k, v in self.labels.items()})
        return merged

    @property
    def effective_taints(self) -> tuple[Taint, ...]:
        pool_taints = parse_taints(self.pool.taints) if self.pool is not None else ()
        node_taints = parse_taints(self.taints)
        return pool_taints + node_taints

    @property
    def checks(self) -> int:
        return (self.checks_passed or 0) + (self.checks_failed or 0)

    @property
    def reputation(self) -> float:
        """0..1, 0.5 for a node never checked (Laplace estimate of the share of passed checks)."""
        return reputation(self.checks_passed or 0, self.checks_failed or 0)

    def issue_token(self) -> str:
        """Replace the agent credential; returns the new token, which is not stored anywhere."""
        token = new_secret()
        self.token_hash = hash_token(token)
        return token

    @property
    def max_gpu_memory_mb(self) -> int:
        best = 0
        for gpu in self.gpu or []:
            try:
                best = max(best, int(float(gpu.get("memory", 0))))
            except (TypeError, ValueError, AttributeError):
                continue
        return best

    def gpu_devices(self):
        from xgpu.scheduling.resources import parse_gpu_devices

        return parse_gpu_devices(self.id or 0, self.gpu)

    @property
    def cpu_cores_total(self) -> float:
        from xgpu.scheduling.resources import parse_cpu_cores

        return parse_cpu_cores(self.cpu)

    @property
    def ram_mb_total(self) -> int:
        from xgpu.scheduling.resources import parse_ram_mb

        return parse_ram_mb(self.ram)
