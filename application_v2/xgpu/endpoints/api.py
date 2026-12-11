"""Inference endpoints: create, invoke, OpenAI-compatible SSE streaming, canary rollouts & agent relay.

- ``POST /endpoints/{id}/invoke`` queues the request (routed via canary weights) and waits up to
  ``wait_seconds`` for the answer (200 when ready, else 202).
- ``POST /v1/chat/completions`` supports OpenAI-compatible non-streaming JSON and live token-by-token
  SSE streaming (``stream=True`` -> ``text/event-stream`` with cancel-on-disconnect).
- ``POST /v1/embeddings`` returns OpenAI-compatible embedding responses.
- ``POST /endpoints/{id}/revisions``, ``PUT /endpoints/{id}/traffic``, ``POST /endpoints/{id}/rollback``
  manage warmup-gated canary deployments and instant rollback.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_server, principal_user, require_principal
from xgpu.auth.principal import Principal
from xgpu.authz.guards import load_editable, load_readable
from xgpu.authz.policy import ENDPOINTS, visible
from xgpu.compute.models import Server
from xgpu.config import get_settings
from xgpu.db import SessionLocal, get_db
from xgpu.endpoints import service
from xgpu.endpoints.models import REQUEST_OPEN, EndpointRequest, EndpointRevision, InferenceEndpoint, RequestStatus
from xgpu.endpoints.runtimes import format_embeddings_response
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.observability import inference_request_duration_seconds, inference_ttft_seconds
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.tenancy.service import resolve_target_project
from xgpu.workloads.base import WorkloadError

router = APIRouter(tags=["endpoints"])
agent_router = APIRouter(prefix="/agent/v1", tags=["agent"])

MAX_BODY_BYTES = 4 * 1024 * 1024  # a request or an answer (base64 images fit)
POLL_SECONDS = 0.05
MAX_CLAIM_WAIT = 25  # below the agent's HTTP timeout

# Humans have every scope; PATs and project service accounts need these (machine clients of the
# OpenAI-compatible API use inference:invoke). Tenant isolation comes from authz.policy.
_invoker = require_principal("inference:invoke")
_manager = require_principal("endpoints:manage")


def _small(value: Any, what: str) -> Any:
    if len(json.dumps(value)) > MAX_BODY_BYTES:
        raise ValueError(f"{what} is larger than {MAX_BODY_BYTES // 2**20} MiB")
    return value


class EndpointCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    project_id: int | None = Field(
        default=None, description="Owning project (defaults to the service account's project); members share it"
    )
    params: dict[str, Any] = Field(
        description="inference-server params: ai_model_id, task, device, runtime, tensor_parallel_size"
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


class EndpointRevisionSchema(BaseModel):
    id: str
    endpoint_id: str
    revision_number: int
    runtime_id: str
    traffic_weight: int
    state: str
    params: dict[str, Any]
    replicas: list[str]
    created_at: datetime
    activated_at: datetime | None


class EndpointRevisionCreateSchema(BaseModel):
    params: dict[str, Any] = Field(
        description="Overrides or full inference-server params (e.g. new ai_model_id or runtime='vllm')"
    )


class TrafficWeightsSchema(BaseModel):
    weights: dict[str, int] = Field(description="Map of revision_id -> weight (0..100), summing to 100")


class RollbackSchema(BaseModel):
    target_revision_id: str


class EndpointSchema(BaseModel):
    id: str
    user_id: int
    project_id: int | None = None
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
    revisions: list[EndpointRevisionSchema] = Field(default_factory=list)


class InvokeSchema(BaseModel):
    input: dict[str, Any] = Field(
        description="e.g. {'prompt': ...}, {'text': ...} or {'image_base64': ...}"
    )
    wait_seconds: float = Field(default=20, ge=0, le=60)
    routing_key: str | None = Field(default=None, max_length=128)

    @field_validator("input")
    @classmethod
    def _input_size(cls, value: dict) -> dict:
        return _small(value, "input")


class RequestSchema(BaseModel):
    id: str
    status: str
    revision_id: str | None = None
    output: Any = None
    error: str | None = None
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, request: EndpointRequest) -> RequestSchema:
        return cls(
            id=request.id,
            status=request.status.value,
            revision_id=request.revision_id,
            output=request.output,
            error=request.error,
            created_at=request.created_at,
            finished_at=request.finished_at,
        )


def _present_revision(endpoint: InferenceEndpoint, rev: EndpointRevision) -> EndpointRevisionSchema:
    return EndpointRevisionSchema(
        id=rev.id,
        endpoint_id=rev.endpoint_id,
        revision_number=rev.revision_number,
        runtime_id=rev.runtime_id,
        traffic_weight=rev.traffic_weight,
        state=rev.state,
        params=rev.params,
        replicas=[job.id for job in service.active_replicas(endpoint, revision_id=rev.id)],
        created_at=rev.created_at,
        activated_at=rev.activated_at,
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
        project_id=endpoint.project_id,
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
        revisions=[_present_revision(endpoint, r) for r in endpoint.revisions],
    )


def _resolve_endpoint_by_model(db: Session, actor: Principal, model: str) -> InferenceEndpoint:
    by_id = db.get(InferenceEndpoint, model)
    if by_id is not None:
        return load_readable(db, actor, ENDPOINTS, by_id.id)
    found = (
        visible(db, actor, ENDPOINTS)
        .filter(InferenceEndpoint.name == model)
        .order_by(InferenceEndpoint.created_at.desc())
        .first()
    )
    if found is None:
        raise HTTPException(status_code=404, detail=f"Inference endpoint {model!r} not found")
    return found


@router.post("/endpoints", response_model=EndpointSchema, status_code=201)
def create_endpoint(
    data: EndpointCreateSchema,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    project_id = resolve_target_project(db, actor, data.project_id)
    scaling = data.model_dump(exclude={"name", "params", "project_id"})
    try:
        endpoint = service.create_endpoint(
            db, storage, principal_user(actor), data.name, data.params, project_id=project_id, **scaling
        )
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return _present(db, endpoint)


@router.get("/endpoints", response_model=Page[EndpointSchema])
def list_endpoints(
    params: PageParams = Depends(),
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    query = visible(db, actor, ENDPOINTS)
    return paginate(
        query, params, InferenceEndpoint.created_at.desc(), lambda e: _present(db, e)
    )


@router.get("/endpoints/{endpoint_id}", response_model=EndpointSchema)
def get_endpoint(
    endpoint_id: str,
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    return _present(db, load_readable(db, actor, ENDPOINTS, endpoint_id))


@router.delete("/endpoints/{endpoint_id}", status_code=204)
def delete_endpoint(
    endpoint_id: str,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
):
    """Stops the replicas; open requests go with the endpoint."""
    endpoint = load_editable(db, actor, ENDPOINTS, endpoint_id, for_update=True)
    service.delete_endpoint(db, endpoint, datetime.utcnow())
    db.commit()
    return Response(status_code=204)


# --- Canary revisions, traffic shifting & rollback (Review #5 / I03) -----------------------------


@router.get("/endpoints/{endpoint_id}/revisions", response_model=list[EndpointRevisionSchema])
def list_revisions(
    endpoint_id: str,
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    endpoint = load_readable(db, actor, ENDPOINTS, endpoint_id)
    return [_present_revision(endpoint, r) for r in endpoint.revisions]


@router.post("/endpoints/{endpoint_id}/revisions", response_model=EndpointRevisionSchema, status_code=201)
def create_revision(
    endpoint_id: str,
    data: EndpointRevisionCreateSchema,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    endpoint = load_editable(db, actor, ENDPOINTS, endpoint_id, for_update=True)
    try:
        rev = service.create_revision(db, storage, principal_user(actor), endpoint, data.params)
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return _present_revision(endpoint, rev)


@router.post("/endpoints/{endpoint_id}/revisions/{revision_id}/ready", response_model=EndpointRevisionSchema)
def mark_revision_ready(
    endpoint_id: str,
    revision_id: str,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
):
    endpoint = load_editable(db, actor, ENDPOINTS, endpoint_id, for_update=True)
    try:
        rev = service.mark_revision_ready(db, endpoint, revision_id, datetime.utcnow())
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return _present_revision(endpoint, rev)


@router.put("/endpoints/{endpoint_id}/traffic", response_model=list[EndpointRevisionSchema])
def set_traffic_weights(
    endpoint_id: str,
    data: TrafficWeightsSchema,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
):
    endpoint = load_editable(db, actor, ENDPOINTS, endpoint_id, for_update=True)
    try:
        revs = service.set_traffic_weights(db, endpoint, data.weights)
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return [_present_revision(endpoint, r) for r in revs]


@router.post("/endpoints/{endpoint_id}/rollback", response_model=EndpointRevisionSchema)
def rollback_endpoint(
    endpoint_id: str,
    data: RollbackSchema,
    actor: Principal = Depends(_manager),
    db: Session = Depends(get_db),
):
    endpoint = load_editable(db, actor, ENDPOINTS, endpoint_id, for_update=True)
    try:
        rev = service.rollback_endpoint(db, endpoint, data.target_revision_id, datetime.utcnow())
    except WorkloadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    db.commit()
    return _present_revision(endpoint, rev)


# --- Synchronous invoke & polling ----------------------------------------------------------------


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
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    started_at = time.perf_counter()
    endpoint = load_readable(db, actor, ENDPOINTS, endpoint_id)
    request = service.submit_request(
        db, endpoint, data.input, datetime.utcnow(), routing_key=data.routing_key
    )
    db.commit()
    if request.revision_id:
        response.headers["X-XGPU-Revision-Id"] = request.revision_id
    request = _wait_for(
        db, request.id, min(data.wait_seconds, get_settings().endpoint_max_wait_seconds)
    )
    if request.status == RequestStatus.DONE:
        inference_request_duration_seconds.observe(max(0.0, time.perf_counter() - started_at))
    elif request.status in REQUEST_OPEN:
        response.status_code = 202
    return RequestSchema.of(request)


@router.get(
    "/endpoints/{endpoint_id}/requests/{request_id}", response_model=RequestSchema
)
def get_request(
    endpoint_id: str,
    request_id: str,
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    load_readable(db, actor, ENDPOINTS, endpoint_id)
    request = db.get(EndpointRequest, request_id)
    if request is None or request.endpoint_id != endpoint_id:
        raise HTTPException(status_code=404, detail="Request not found")
    return RequestSchema.of(request)


# --- OpenAI-compatible /v1/chat/completions (live SSE streaming) & /v1/embeddings (Review #5) ----


class ChatMessageSchema(BaseModel):
    role: str = Field(min_length=1, max_length=32)
    content: str = Field(max_length=100_000)


class ChatCompletionCreateSchema(BaseModel):
    model: str = Field(min_length=1, max_length=200, description="Endpoint id or readable endpoint name")
    messages: list[ChatMessageSchema] = Field(min_length=1, max_length=256)
    stream: bool = False
    max_tokens: int = Field(default=256, ge=1, le=4096)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    wait_seconds: float = Field(default=30.0, ge=0.0, le=120.0)
    routing_key: str | None = Field(default=None, max_length=128)


class EmbeddingsCreateSchema(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    input: str | list[str]
    wait_seconds: float = Field(default=30.0, ge=0.0, le=120.0)
    routing_key: str | None = Field(default=None, max_length=128)


@router.post("/v1/chat/completions")
async def chat_completions(
    data: ChatCompletionCreateSchema,
    http_request: Request,
    response: Response,
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    """OpenAI-compatible chat completions with live token-by-token SSE streaming (I02 + I03)."""
    started_at = time.perf_counter()
    endpoint = _resolve_endpoint_by_model(db, actor, data.model)
    prompt = "\n".join(f"{m.role}: {m.content}" for m in data.messages)
    req_payload = {
        "prompt": prompt,
        "messages": [m.model_dump() for m in data.messages],
        "max_tokens": data.max_tokens,
        "max_new_tokens": data.max_tokens,
        "temperature": data.temperature,
        "stream": data.stream,
    }
    ep_req = service.submit_request(
        db, endpoint, req_payload, datetime.utcnow(), routing_key=data.routing_key
    )
    db.commit()
    request_id = ep_req.id
    revision_id = ep_req.revision_id
    max_wait = min(data.wait_seconds, get_settings().endpoint_max_wait_seconds)

    if data.stream:

        def _cancel_on_disconnect() -> None:
            with SessionLocal() as cancel_db:
                if service.cancel_request(cancel_db, request_id, datetime.utcnow()):
                    cancel_db.commit()

        async def _sse_generator():
            sent = 0
            ttft_recorded = False
            finished = False
            deadline = time.monotonic() + max_wait
            try:
                while True:
                    if await http_request.is_disconnected():
                        _cancel_on_disconnect()
                        return
                    with SessionLocal() as poll_db:
                        row = poll_db.get(EndpointRequest, request_id)
                        if row is None:
                            finished = True
                            return
                        chunks = list(row.stream_chunks or [])
                        status = row.status
                        output = row.output
                        err = row.error
                    while sent < len(chunks):
                        tok = chunks[sent]
                        sent += 1
                        if not ttft_recorded:
                            inference_ttft_seconds.observe(max(0.0, time.perf_counter() - started_at))
                            ttft_recorded = True
                        evt = {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": data.model,
                            "revision_id": revision_id,
                            "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}],
                        }
                        yield f"data: {json.dumps(evt)}\n\n"
                    if status == RequestStatus.DONE:
                        finished = True
                        # Non-streaming replica answered via output["text"] without incremental chunks:
                        # record full request duration rather than polluting TTFT.
                        if sent == 0 and isinstance(output, dict) and output.get("text"):
                            evt = {
                                "id": request_id,
                                "object": "chat.completion.chunk",
                                "model": data.model,
                                "revision_id": revision_id,
                                "choices": [{"index": 0, "delta": {"content": str(output["text"])}, "finish_reason": None}],
                            }
                            yield f"data: {json.dumps(evt)}\n\n"
                        inference_request_duration_seconds.observe(max(0.0, time.perf_counter() - started_at))
                        done_evt = {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": data.model,
                            "revision_id": revision_id,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        }
                        yield f"data: {json.dumps(done_evt)}\n\n"
                        yield "data: [DONE]\n\n"
                        return
                    if status == RequestStatus.FAILED:
                        finished = True
                        err_evt = {"id": request_id, "error": err or "inference failed"}
                        yield f"data: {json.dumps(err_evt)}\n\n"
                        yield "data: [DONE]\n\n"
                        return
                    if time.monotonic() >= deadline:
                        _cancel_on_disconnect()
                        finished = True
                        timeout_evt = {
                            "id": request_id,
                            "object": "chat.completion.chunk",
                            "model": data.model,
                            "revision_id": revision_id,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                        }
                        yield f"data: {json.dumps(timeout_evt)}\n\n"
                        yield "data: [DONE]\n\n"
                        return
                    await asyncio.sleep(POLL_SECONDS)
            except (asyncio.CancelledError, GeneratorExit):
                if not finished:
                    _cancel_on_disconnect()
                raise

        # X-Accel-Buffering: nginx (frontend proxy, ingress-nginx) must not hold back SSE tokens
        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        if revision_id:
            headers["X-XGPU-Revision-Id"] = revision_id
        return StreamingResponse(_sse_generator(), media_type="text/event-stream", headers=headers)

    deadline = time.monotonic() + max_wait
    while True:
        db.expire_all()
        done_req = db.get(EndpointRequest, request_id)
        if done_req.status not in REQUEST_OPEN or time.monotonic() >= deadline:
            break
        db.rollback()
        await asyncio.sleep(POLL_SECONDS)
    if revision_id:
        response.headers["X-XGPU-Revision-Id"] = revision_id
    if done_req.status in REQUEST_OPEN:
        response.status_code = 202
        return {"id": done_req.id, "status": done_req.status.value, "revision_id": revision_id}
    if done_req.status == RequestStatus.FAILED:
        raise HTTPException(status_code=502, detail=done_req.error or "Inference failed")
    inference_request_duration_seconds.observe(max(0.0, time.perf_counter() - started_at))
    text = (done_req.output or {}).get("text", "") if isinstance(done_req.output, dict) else str(done_req.output)
    return {
        "id": done_req.id,
        "object": "chat.completion",
        "model": data.model,
        "revision_id": revision_id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
    }


@router.post("/v1/embeddings")
def create_embeddings(
    data: EmbeddingsCreateSchema,
    response: Response,
    actor: Principal = Depends(_invoker),
    db: Session = Depends(get_db),
):
    endpoint = _resolve_endpoint_by_model(db, actor, data.model)
    texts = [data.input] if isinstance(data.input, str) else list(data.input)
    ep_req = service.submit_request(
        db,
        endpoint,
        {"text": texts[0] if len(texts) == 1 else texts, "texts": texts},
        datetime.utcnow(),
        routing_key=data.routing_key,
    )
    db.commit()
    if ep_req.revision_id:
        response.headers["X-XGPU-Revision-Id"] = ep_req.revision_id
    done_req = _wait_for(
        db, ep_req.id, min(data.wait_seconds, get_settings().endpoint_max_wait_seconds)
    )
    if done_req.status in REQUEST_OPEN:
        response.status_code = 202
        return {"id": done_req.id, "status": done_req.status.value, "revision_id": ep_req.revision_id}
    if done_req.status == RequestStatus.FAILED:
        raise HTTPException(status_code=502, detail=done_req.error or "Embedding inference failed")
    out = done_req.output or {}
    if isinstance(out, dict) and "embeddings" in out:
        vectors = out["embeddings"]
    elif isinstance(out, dict) and "embedding" in out:
        vectors = [out["embedding"]]
    else:
        vectors = []
    prompt_tokens = sum(len(t.split()) for t in texts)
    return format_embeddings_response(model=data.model, vectors=vectors, prompt_tokens=prompt_tokens)


# --- agent side: a replica's agent claims requests, streams chunks and sends answers back --------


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


class StreamChunkSchema(BaseModel):
    request_id: str
    tokens: list[str] = Field(default_factory=list, max_length=256)
    done: bool = False
    error: str | None = Field(default=None, max_length=10_000)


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
    ``stop`` tells the agent the attempt ended (replica cancelled), and ``cancelled_request_ids``
    propagates client-side SSE disconnects to the running worker."""
    deadline = time.monotonic() + data.wait_seconds
    while True:
        attempt = _replica_attempt(db, server, attempt_id)
        if attempt.status not in ATTEMPT_ACTIVE:
            db.rollback()
            return {"requests": [], "cancelled_request_ids": [], "stop": True}
        found = service.claim_requests(db, attempt, data.limit, datetime.utcnow())
        payload = [{"id": request.id, "input": request.input} for request in found]
        cancelled = service.cancelled_requests_for_attempt(db, attempt.id)
        db.commit()
        if payload or cancelled or time.monotonic() >= deadline:
            return {"requests": payload, "cancelled_request_ids": cancelled, "stop": False}
        time.sleep(POLL_SECONDS)


@agent_router.post("/attempts/{attempt_id}/chunks")
def stream_chunks(
    attempt_id: int,
    data: StreamChunkSchema,
    server: Server = Depends(get_current_server),
    db: Session = Depends(get_db),
):
    """Push incremental generated tokens for a claimed streaming request (SSE)."""
    attempt = _replica_attempt(db, server, attempt_id)
    ok = service.append_stream_chunks(
        db,
        attempt,
        data.request_id,
        data.tokens,
        done=data.done,
        error=data.error,
        now=datetime.utcnow(),
    )
    cancelled = service.cancelled_requests_for_attempt(db, attempt.id)
    db.commit()
    return {"accepted": ok, "cancelled": not ok, "cancelled_request_ids": cancelled}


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
