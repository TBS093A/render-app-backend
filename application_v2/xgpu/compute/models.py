import enum

from sqlalchemy import JSON, Boolean, Column, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.auth.tokens import hash_token, new_secret
from xgpu.db import Base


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


class Server(Base):
    """A compute node registered by a user.

    Its agent authenticates with a bearer token that is shown once (on creation or rotation) and
    stored only as a hash.
    """

    __tablename__ = "servers"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    gpu = Column(JSON, nullable=True)  # list of {"name": str, "memory": MB} reported by the agent
    cpu = Column(JSON, nullable=True)
    ram = Column(String)
    type = Column(Enum(ServerType))
    worker_type = Column(Enum(WorkerType), nullable=True)
    description = Column(String)
    status = Column(Enum(ServerStatus), default=ServerStatus.OFFLINE)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    is_shared = Column(Boolean, default=False)
    tasks_limit = Column(Integer, default=1)

    # Scheduling metadata (reported by the agent through PUT /agent/v1/self)
    site = Column(String, nullable=False, default="default", server_default="default")
    labels = Column(JSON, nullable=True)
    capabilities = Column(JSON, nullable=True)  # workload type names this node can run
    # Where the other nodes of its site reach it (e.g. its WireGuard overlay IP): gangs need one
    address = Column(String(255), nullable=True)
    last_heartbeat_at = Column(DateTime, nullable=True, index=True)
    last_metrics = Column(JSON, nullable=True)

    # Result verification: checks of this node's output that agreed / disagreed with another node.
    checks_passed = Column(Integer, nullable=False, default=0, server_default="0")
    checks_failed = Column(Integer, nullable=False, default=0, server_default="0")

    user = relationship("User", back_populates="servers")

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
