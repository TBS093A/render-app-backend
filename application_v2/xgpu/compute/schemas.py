from datetime import datetime

from pydantic import BaseModel

from xgpu.compute.models import ServerStatus, ServerType, WorkerType


class ServerCreateSchema(BaseModel):
    name: str
    type: ServerType
    worker_type: WorkerType | None = None
    description: str
    is_shared: bool = False
    tasks_limit: int = 1


class ServerUpdateSchema(BaseModel):
    name: str | None = None
    type: ServerType | None = None
    description: str | None = None
    is_shared: bool | None = None
    tasks_limit: int | None = None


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
    is_shared: bool
    tasks_limit: int
    site: str
    labels: dict | None = None
    capabilities: list[str] | None = None
    last_heartbeat_at: datetime | None = None
    # result verification record: checks of this node's output on other nodes
    checks_passed: int = 0
    checks_failed: int = 0
    reputation: float = 0.5

    model_config = {"from_attributes": True}


class ServerWithTokenSchema(ServerResponseSchema):
    """Returned only when a token is issued (creation, rotation): the one time it is visible."""

    token: str
