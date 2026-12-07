"""Inference endpoints: create, invoke, inspect, delete; and the replicas' agent side.

``POST /endpoints/{id}/invoke`` queues the request and waits up to ``wait_seconds`` for the answer:
200 with the output when it came in time, else 202 with the request to poll
(``GET /endpoints/{id}/requests/{request_id}``). With ``min_replicas`` 0 the first request
starts a replica (image, model download, model load), so it usually returns 202.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user, get_current_server
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import ENDPOINTS, visible
from xgpu.compute.models import Server
from xgpu.config import get_settings
from xgpu.db import get_db
from xgpu.endpoints import service
from xgpu.endpoints.models import REQUEST_OPEN, EndpointRequest, InferenceEndpoint
from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.workloads.base import WorkloadError

router = APIRouter(tags=["endpoints"])
agent_router = APIRouter(prefix="/agent/v1", tags=["agent"])

MAX_BODY_BYTES = 4 * 1024 * 1024  # a request or an answer (base64 images fit)
POLL_SECONDS = 0.25
MAX_CLAIM_WAIT = 25  # below the agent's HTTP timeout


def _small(value: Any, what: str) -> Any:
    if len(json.dumps(value)) > MAX_BODY_BYTES:
        raise ValueError(f"{what} is larger than {MAX_BODY_BYTES // 2**20} MiB")
    return value


class EndpointCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    params: dict[str, Any] = Field(
        description="inference-server params: ai_model_id, task, device, min_gpu_memory_mb"
    )
    min_replicas: int = Field(
        default=0, ge=0, le=10, description="0: scale to zero when idle"
    )
    max_replicas: int = Field(default=1, ge=1, le=10)
    target_backlog: int = Field(
        default=8,
        ge=1,
        le=1_000,
        description="Open requests per replica before scaling up",
    )
    idle_seconds: int = Field(
        default=600,
        ge=30,
        le=7 * 24 * 3600,
        description="Scale down after this long idle",
    )

    @model_validator(mode="after")
    def _replicas(self):
        if self.min_replicas > self.max_replicas:
            raise ValueError("min_replicas must be <= max_replicas")
        return self


class EndpointSchema(BaseModel):
    id: str
    user_id: int
    name: str
    params: dict
    min_replicas: int
    max_replicas: int
    target_backlog: int
    idle_seconds: int
    created_at: datetime
    last_request_at: datetime | None
    replicas: list[str]  # ids of the active replica jobs
    open_requests: int


class InvokeSchema(BaseModel):
    input: dict[str, Any] = Field(
        description="e.g. {'prompt': ...}, {'text': ...} or {'image_base64': ...}"
    )
    wait_seconds: float = Field(default=20, ge=0, le=60)

    @field_validator("input")
    @classmethod
    def _input_size(cls, value: dict) -> dict:
        return _small(value, "input")


class RequestSchema(BaseModel):
    id: str
    status: str
    output: Any = None
    error: str | None = None
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, request: EndpointRequest) -> RequestSchema:
        return cls(
            id=request.id,
            status=request.status.value,
            output=request.output,
            error=request.error,
            created_at=request.created_at,
            finished_at=request.finished_at,
        )


def _present(db: Session, endpoint: InferenceEndpoint) -> EndpointSchema:
    open_requests = (
        db.query(EndpointRequest)
        .filter(
            EndpointRequest.endpoint_id == endpoint.id,
            EndpointRequest.status.in_(list(REQUEST_OPEN)),
        )
        .count()
    )
    return EndpointSchema(
        id=endpoint.id,
        user_id=endpoint.user_id,
        name=endpoint.name,
        params=endpoint.params,
        min_replicas=endpoint.min_replicas,
        max_replicas=endpoint.max_replicas,
        target_backlog=endpoint.target_backlog,
        idle_seconds=endpoint.idle_seconds,
        created_at=endpoint.created_at,
        last_request_at=endpoint.last_request_at,
        replicas=[job.id for job in service.active_replicas(endpoint)],
        open_requests=open_requests,
    )


@router.post("/endpoints", response_model=EndpointSchema, status_code=201)
def create_endpoint(
    data: EndpointCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    scaling = data.model_dump(exclude={"name", "params"})
    try:
        endpoint = service.create_endpoint(
            db, storage, current_user, data.name, data.params, **scaling
        )
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return _present(db, endpoint)


@router.get("/endpoints", response_model=Page[EndpointSchema])
def list_endpoints(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    query = visible(db, current_user, ENDPOINTS)
    return paginate(
        query, params, InferenceEndpoint.created_at.desc(), lambda e: _present(db, e)
    )


@router.get("/endpoints/{endpoint_id}", response_model=EndpointSchema)
def get_endpoint(
    endpoint_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return _present(db, load_readable(db, current_user, ENDPOINTS, endpoint_id))


@router.delete("/endpoints/{endpoint_id}", status_code=204)
def delete_endpoint(
    endpoint_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    """Stops the replicas; open requests go with the endpoint."""
    endpoint = load_editable(db, current_user, ENDPOINTS, endpoint_id, for_update=True)
    service.delete_endpoint(db, endpoint, datetime.utcnow())
    db.commit()
    return Response(status_code=204)


def _wait_for(db: Session, request_id: str, seconds: float) -> EndpointRequest:
    deadline = time.monotonic() + seconds
    while True:
        db.expire_all()
        request = db.get(EndpointRequest, request_id)
        if request.status not in REQUEST_OPEN or time.monotonic() >= deadline:
            return request
        db.rollback()  # no transaction held while waiting
        time.sleep(POLL_SECONDS)


@router.post("/endpoints/{endpoint_id}/invoke", response_model=RequestSchema)
def invoke(
    endpoint_id: str,
    data: InvokeSchema,
    response: Response,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    endpoint = load_readable(db, current_user, ENDPOINTS, endpoint_id)
    request = service.submit_request(db, endpoint, data.input, datetime.utcnow())
    db.commit()
    request = _wait_for(
        db, request.id, min(data.wait_seconds, get_settings().endpoint_max_wait_seconds)
    )
    if request.status in REQUEST_OPEN:
        response.status_code = 202
    return RequestSchema.of(request)


@router.get(
    "/endpoints/{endpoint_id}/requests/{request_id}", response_model=RequestSchema
)
def get_request(
    endpoint_id: str,
    request_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    load_readable(db, current_user, ENDPOINTS, endpoint_id)
    request = db.get(EndpointRequest, request_id)
    if request is None or request.endpoint_id != endpoint_id:
        raise HTTPException(status_code=404, detail="Request not found")
    return RequestSchema.of(request)


# --- agent side: a replica's agent claims requests and sends the answers back --------------------


class ClaimSchema(BaseModel):
    limit: int = Field(default=4, ge=1, le=64)
    wait_seconds: float = Field(default=20, ge=0, le=MAX_CLAIM_WAIT)


class AnswerSchema(BaseModel):
    id: str
    output: Any = None
    error: str | None = Field(default=None, max_length=10_000)

    @field_validator("output")
    @classmethod
    def _output_size(cls, value: Any) -> Any:
        return _small(value, "output")


class AnswersSchema(BaseModel):
    answers: list[AnswerSchema] = Field(max_length=64)


def _replica_attempt(db: Session, server: Server, attempt_id: int):
    attempt = jobs.lock_attempt(db, attempt_id)
    if attempt is None or attempt.server_id != server.id:
        raise HTTPException(status_code=404, detail="Attempt not found")
    return attempt


@agent_router.post("/attempts/{attempt_id}/requests")
def claim(
    attempt_id: int,
    data: ClaimSchema,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    """Long poll: the oldest pending requests of the replica's endpoint, as soon as there are any.
    ``stop`` tells the agent the attempt ended (replica cancelled)."""
    deadline = time.monotonic() + data.wait_seconds
    while True:
        attempt = _replica_attempt(db, server, attempt_id)
        if attempt.status not in ATTEMPT_ACTIVE:
            db.rollback()
            return {"requests": [], "stop": True}
        found = service.claim_requests(db, attempt, data.limit, datetime.utcnow())
        payload = [{"id": request.id, "input": request.input} for request in found]
        db.commit()
        if payload or time.monotonic() >= deadline:
            return {"requests": payload, "stop": False}
        time.sleep(POLL_SECONDS)


@agent_router.post("/attempts/{attempt_id}/responses")
def answer(
    attempt_id: int,
    data: AnswersSchema,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    attempt = _replica_attempt(db, server, attempt_id)
    now = datetime.utcnow()
    accepted = [
        a.id
        for a in data.answers
        if service.answer_request(db, attempt, a.id, a.output, a.error, now)
    ]
    db.commit()
    return {"accepted": accepted}
