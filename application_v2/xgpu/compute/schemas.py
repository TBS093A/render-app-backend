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
    shared: bool | None = False
    status: ServerStatus
    # Only returned to the owner and admins: the token is the agent's credential.
    token: str | None = None
    is_shared: bool
    tasks_limit: int
    site: str
    labels: dict | None = None
    capabilities: list[str] | None = None
    last_heartbeat_at: datetime | None = None

    model_config = {"from_attributes": True}


class ServerListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: list[ServerResponseSchema]
