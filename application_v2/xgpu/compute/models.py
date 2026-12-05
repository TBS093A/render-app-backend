import enum
import secrets

from sqlalchemy import JSON, Boolean, Column, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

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


def generate_server_token() -> str:
    return secrets.token_urlsafe(32)


class Server(Base):
    """A compute node registered by a user; its agent authenticates with ``token``."""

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
    shared = Column(Boolean, default=False)
    status = Column(Enum(ServerStatus), default=ServerStatus.OFFLINE)
    token = Column(String, unique=True)
    is_shared = Column(Boolean, default=False)
    tasks_limit = Column(Integer, default=1)

    # Scheduling metadata (reported by the agent through PUT /agent/v1/self)
    site = Column(String, nullable=False, default="default", server_default="default")
    labels = Column(JSON, nullable=True)
    capabilities = Column(JSON, nullable=True)  # workload type names this node can run
    last_heartbeat_at = Column(DateTime, nullable=True, index=True)
    last_metrics = Column(JSON, nullable=True)

    user = relationship("User", back_populates="servers")

    @property
    def max_gpu_memory_mb(self) -> int:
        best = 0
        for gpu in self.gpu or []:
            try:
                best = max(best, int(float(gpu.get("memory", 0))))
            except (TypeError, ValueError, AttributeError):
                continue
        return best
