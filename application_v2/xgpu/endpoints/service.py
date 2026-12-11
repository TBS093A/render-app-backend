"""Inference endpoints: request queue, swappable runtimes, streaming chunks, canary revisions & autoscaling.

A request is PENDING until a replica's agent claims it (CLAIMED, with the replica's attempt),
optionally streams incremental tokens via ``append_stream_chunks``, and finishes as DONE or FAILED.
Endpoints maintain immutable ``EndpointRevision`` rows (Rev 1 created automatically at 100% weight),
supporting warmup-gated canary traffic weights, deterministic weighted routing, and instant rollback.
"""

from __future__ import annotations

import hashlib
import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from xgpu.config import get_settings
from xgpu.endpoints.models import (
    REQUEST_OPEN,
    EndpointRequest,
    EndpointRevision,
    InferenceEndpoint,
    RequestStatus,
)
from xgpu.endpoints.runtimes import RevisionState, get_serving_runtime
from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import ATTEMPT_ACTIVE, JOB_TERMINAL, JobStatus
from xgpu.jobs.models import Attempt, Job
from xgpu.storage.base import Storage
from xgpu.workloads.base import WorkloadError

logger = logging.getLogger(__name__)

SERVER_WORKLOAD = "inference-server"


def create_endpoint(
    db: Session,
    storage: Storage,
    user: User,
    name: str,
    params: dict,
    *,
    project_id: int | None = None,
    **scaling,
) -> InferenceEndpoint:
    """Validated by the replica workload itself, so an endpoint never holds params its replicas reject."""
    from xgpu.workloads import get_workload

    workload = get_workload(SERVER_WORKLOAD)
    checked = workload.validate(db, user, {**params, "endpoint_id": None, "revision_id": None})
    clean_params = checked.model_dump(mode="json", exclude={"endpoint_id", "revision_id"})
    now = datetime.utcnow()
    endpoint = InferenceEndpoint(
        user_id=user.id,
        project_id=project_id,
        name=name,
        params=clean_params,
        **scaling,
    )
    db.add(endpoint)
    db.flush()
    rev1 = EndpointRevision(
        endpoint_id=endpoint.id,
        revision_number=1,
        params=clean_params,
        runtime_id=str(clean_params.get("runtime", "simple-transformers")),
        traffic_weight=100,
        state=RevisionState.ACTIVE.value,
        created_at=now,
        activated_at=now,
    )
    db.add(rev1)
    db.flush()
    db.expire(endpoint, ["revisions"])
    return endpoint


def create_revision(
    db: Session,
    storage: Storage,
    user: User,
    endpoint: InferenceEndpoint,
    params: dict,
) -> EndpointRevision:
    """Create a new immutable WARMING_UP revision (0% traffic until warmed up and promoted)."""
    from xgpu.workloads import get_workload

    workload = get_workload(SERVER_WORKLOAD)
    merged = {**endpoint.params, **params, "endpoint_id": None, "revision_id": None}
    checked = workload.validate(db, user, merged)
    clean_params = checked.model_dump(mode="json", exclude={"endpoint_id", "revision_id"})
    runtime_id = str(clean_params.get("runtime", "simple-transformers"))
    get_serving_runtime(runtime_id)  # guarantees runtime exists in registry

    next_num = max((r.revision_number for r in endpoint.revisions), default=0) + 1
    rev = EndpointRevision(
        endpoint_id=endpoint.id,
        revision_number=next_num,
        params=clean_params,
        runtime_id=runtime_id,
        traffic_weight=0,
        state=RevisionState.WARMING_UP.value,
        created_at=datetime.utcnow(),
    )
    db.add(rev)
    db.flush()
    db.expire(endpoint, ["revisions"])
    return rev


def mark_revision_ready(
    db: Session,
    endpoint: InferenceEndpoint,
    revision_id: str,
    now: datetime,
) -> EndpointRevision:
    rev = next((r for r in endpoint.revisions if r.id == revision_id), None)
    if rev is None:
        raise WorkloadError(f"Revision {revision_id!r} not found", status_code=404)
    rev.state = RevisionState.ACTIVE.value
    if rev.activated_at is None:
        rev.activated_at = now
    if not any(r.traffic_weight > 0 for r in endpoint.revisions):
        rev.traffic_weight = 100
    db.flush()
    return rev


def set_traffic_weights(
    db: Session,
    endpoint: InferenceEndpoint,
    weights_by_revision: dict[str, int],
) -> list[EndpointRevision]:
    """Shift canary traffic weights strictly to warmed-up ACTIVE revisions (sum must be 100)."""
    if sum(weights_by_revision.values()) != 100:
        raise WorkloadError("Traffic weights across revisions must sum to 100", status_code=422)
    by_id = {r.id: r for r in endpoint.revisions}
    for rev_id, weight in weights_by_revision.items():
        if weight < 0:
            raise WorkloadError("Traffic weights must be >= 0", status_code=422)
        rev = by_id.get(rev_id)
        if rev is None:
            raise WorkloadError(f"Revision {rev_id!r} not found", status_code=404)
        if weight > 0 and rev.state != RevisionState.ACTIVE.value:
            raise WorkloadError(
                f"Cannot shift {weight}% traffic to revision {rev_id!r} in state {rev.state} (must be ACTIVE)",
                status_code=409,
            )
    for rev in endpoint.revisions:
        new_w = weights_by_revision.get(rev.id, 0)
        if rev.traffic_weight > 0 and new_w == 0:
            rev.state = RevisionState.DRAINING.value
        rev.traffic_weight = new_w
    db.flush()
    return list(endpoint.revisions)


def rollback_endpoint(
    db: Session,
    endpoint: InferenceEndpoint,
    target_revision_id: str,
    now: datetime,
) -> EndpointRevision:
    """Immediately route 100% traffic back to a previous revision and drain the faulty one."""
    target = next((r for r in endpoint.revisions if r.id == target_revision_id), None)
    if target is None:
        raise WorkloadError(f"Revision {target_revision_id!r} not found", status_code=404)
    target.state = RevisionState.ACTIVE.value
    if target.activated_at is None:
        target.activated_at = now
    for rev in endpoint.revisions:
        if rev.id == target.id:
            rev.traffic_weight = 100
        else:
            if rev.traffic_weight > 0 or rev.state == RevisionState.ACTIVE.value:
                rev.state = RevisionState.DRAINING.value
            rev.traffic_weight = 0
    endpoint.params = dict(target.params)
    db.flush()
    return target


def route_revision(
    endpoint: InferenceEndpoint,
    routing_key: str | int | None = None,
) -> EndpointRevision | None:
    """Deterministic weighted canary routing across ACTIVE revisions."""
    active = [
        r
        for r in endpoint.revisions
        if r.state == RevisionState.ACTIVE.value and r.traffic_weight > 0
    ]
    if not active:
        return None
    if len(active) == 1:
        return active[0]
    if isinstance(routing_key, int):
        bucket = routing_key % 100
    else:
        digest = hashlib.sha256(str(routing_key or "").encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "big") % 100
    cumulative = 0
    for rev in active:
        cumulative += rev.traffic_weight
        if bucket < cumulative:
            return rev
    return active[-1]


def submit_request(
    db: Session,
    endpoint: InferenceEndpoint,
    data: dict,
    now: datetime,
    *,
    routing_key: str | int | None = None,
    revision_id: str | None = None,
) -> EndpointRequest:
    chosen_rev_id = revision_id
    if chosen_rev_id is None:
        chosen = route_revision(endpoint, routing_key=routing_key if routing_key is not None else now.isoformat())
        chosen_rev_id = chosen.id if chosen is not None else None
    request = EndpointRequest(
        endpoint_id=endpoint.id,
        revision_id=chosen_rev_id,
        input=data,
        status=RequestStatus.PENDING,
        created_at=now,
    )
    endpoint.last_request_at = now
    db.add(request)
    db.flush()
    return request


def active_replicas(endpoint: InferenceEndpoint, revision_id: str | None = None) -> list[Job]:
    return [
        job
        for job in endpoint.replicas
        if job.status not in JOB_TERMINAL
        and not job.cancel_requested
        and (revision_id is None or job.revision_id == revision_id)
    ]


def delete_endpoint(db: Session, endpoint: InferenceEndpoint, now: datetime) -> None:
    for job in active_replicas(endpoint):
        jobs.cancel_job(db, job, now)
    db.delete(endpoint)


# --- the replicas' side (agent API) -------------------------------------------------------------


def claim_requests(
    db: Session, attempt: Attempt, limit: int, now: datetime
) -> list[EndpointRequest]:
    """The oldest pending requests of the attempt's endpoint (and revision), now held by this attempt."""
    job = attempt.task.job
    endpoint_id = job.endpoint_id
    if endpoint_id is None:
        return []
    query = db.query(EndpointRequest).filter(
        EndpointRequest.endpoint_id == endpoint_id,
        EndpointRequest.status == RequestStatus.PENDING,
    )
    if job.revision_id is not None:
        query = query.filter(
            or_(
                EndpointRequest.revision_id == job.revision_id,
                EndpointRequest.revision_id.is_(None),
            )
        )
    found = (
        query.order_by(EndpointRequest.created_at)
        .with_for_update(skip_locked=True)
        .limit(limit)
        .all()
    )
    for request in found:
        request.status, request.attempt_id, request.claimed_at = (
            RequestStatus.CLAIMED,
            attempt.id,
            now,
        )
    return found


def append_stream_chunks(
    db: Session,
    attempt: Attempt,
    request_id: str,
    tokens: list[str],
    *,
    done: bool = False,
    error: str | None = None,
    now: datetime,
) -> bool:
    """Append live token chunks from a streaming replica; optionally finalize request when done."""
    request = db.get(EndpointRequest, request_id, with_for_update=True)
    if (
        request is None
        or request.attempt_id != attempt.id
        or request.status != RequestStatus.CLAIMED
    ):
        return False
    chunks = list(request.stream_chunks or [])
    if tokens:
        chunks.extend(str(t) for t in tokens)
        request.stream_chunks = chunks
    if error:
        request.status = RequestStatus.FAILED
        request.error = error
        request.finished_at = now
    elif done:
        request.status = RequestStatus.DONE
        request.output = {"text": "".join(chunks), "tokens": chunks}
        request.finished_at = now
    return True


def answer_request(
    db: Session,
    attempt: Attempt,
    request_id: str,
    output,
    error: str | None,
    now: datetime,
) -> bool:
    """False when the request is no longer this attempt's (requeued after a lost lease, timed out)."""
    request = db.get(EndpointRequest, request_id, with_for_update=True)
    if (
        request is None
        or request.attempt_id != attempt.id
        or request.status != RequestStatus.CLAIMED
    ):
        return False
    request.status = RequestStatus.FAILED if error else RequestStatus.DONE
    request.output, request.error, request.finished_at = (
        (None if error else output),
        error,
        now,
    )
    return True


# --- reconciler ----------------------------------------------------------------------------------


def desired_replicas(
    endpoint: InferenceEndpoint, open_requests: int, current: int, now: datetime
) -> int:
    """One replica per ``target_backlog`` open requests, within min..max; with nothing waiting the
    current replicas stay until ``idle_seconds`` after the last request, then min_replicas."""
    if open_requests:
        wanted = math.ceil(open_requests / max(1, endpoint.target_backlog))
        return max(
            endpoint.min_replicas, min(endpoint.max_replicas, max(wanted, current))
        )
    idle = (
        endpoint.last_request_at is None
        or now - endpoint.last_request_at >= timedelta(seconds=endpoint.idle_seconds)
    )
    return (
        endpoint.min_replicas
        if idle
        else max(endpoint.min_replicas, min(current, endpoint.max_replicas))
    )


def _expire_requests(
    db: Session, endpoint: InferenceEndpoint, now: datetime, timeout: timedelta
) -> list[EndpointRequest]:
    """Requeues requests of replicas that stopped, fails those waiting too long; the open ones."""
    open_requests = (
        db.query(EndpointRequest)
        .filter(
            EndpointRequest.endpoint_id == endpoint.id,
            EndpointRequest.status.in_(list(REQUEST_OPEN)),
        )
        .all()
    )
    still_open = []
    for request in open_requests:
        if request.status == RequestStatus.CLAIMED:
            attempt = (
                db.get(Attempt, request.attempt_id) if request.attempt_id else None
            )
            if attempt is None or attempt.status not in ATTEMPT_ACTIVE:
                request.status, request.attempt_id, request.claimed_at = (
                    RequestStatus.PENDING,
                    None,
                    None,
                )
        if now - request.created_at >= timeout:
            request.status, request.error, request.finished_at = (
                RequestStatus.FAILED,
                "timed out",
                now,
            )
            continue
        still_open.append(request)
    return still_open


RESTART_BACKOFF = timedelta(seconds=60)


def _failing(endpoint: InferenceEndpoint, now: datetime, revision_id: str | None = None) -> bool:
    """A replica failed a moment ago (e.g. the model does not load): wait before starting another."""
    return any(
        job.status == JobStatus.FAILED
        and job.finished_at
        and now - job.finished_at < RESTART_BACKOFF
        and (revision_id is None or job.revision_id == revision_id)
        for job in endpoint.replicas
    )


def _spawn_replicas(
    db: Session,
    storage: Storage,
    endpoint: InferenceEndpoint,
    user: User,
    params: dict,
    count: int,
    *,
    revision_id: str | None,
) -> None:
    full_params = {**params, "endpoint_id": endpoint.id, "revision_id": revision_id}
    for _ in range(count):
        try:
            with db.begin_nested():
                jobs.submit_job(
                    db,
                    storage,
                    user,
                    SERVER_WORKLOAD,
                    full_params,
                    endpoint_id=endpoint.id,
                    revision_id=revision_id,
                    project_id=endpoint.project_id,  # replicas count against the project's budget
                )
        except WorkloadError as exc:
            logger.warning("Endpoint %s cannot start a replica: %s", endpoint.id, exc)
            return


def cancel_request(db: Session, request_id: str, now: datetime, reason: str = "client disconnected") -> bool:
    """Cancel an open inference request (e.g. on SSE client disconnect) so workers abort generation."""
    req = db.get(EndpointRequest, request_id)
    if req is None or req.status not in REQUEST_OPEN:
        return False
    req.status = RequestStatus.FAILED
    req.error = reason
    req.finished_at = now
    return True


def cancelled_requests_for_attempt(db: Session, attempt_id: int) -> list[str]:
    """Return IDs of requests claimed by ``attempt_id`` that were cancelled by client disconnect."""
    rows = (
        db.query(EndpointRequest.id)
        .filter(
            EndpointRequest.attempt_id == attempt_id,
            EndpointRequest.status == RequestStatus.FAILED,
            EndpointRequest.error == "client disconnected",
        )
        .all()
    )
    return [row[0] for row in rows]


def _scale_revision(
    db: Session,
    storage: Storage,
    endpoint: InferenceEndpoint,
    user: User,
    rev: EndpointRevision,
    rev_open_requests: int,
    now: datetime,
) -> None:
    from xgpu.jobs.domain import AttemptStatus

    replicas = active_replicas(endpoint, revision_id=rev.id)
    if rev.state == RevisionState.WARMING_UP.value:
        # Promote automatically ONLY once a replica attempt reports model readiness (attempt.ready_at),
        # never prematurely when the container merely starts downloading/loading weights.
        if any(
            attempt.status == AttemptStatus.RUNNING and attempt.ready_at is not None
            for job in replicas
            for task in job.tasks
            for attempt in task.attempt_list
        ):
            rev.state = RevisionState.ACTIVE.value
            rev.activated_at = rev.activated_at or now
            return
        wanted = 1
    elif rev.state == RevisionState.DRAINING.value:
        wanted = 1 if rev_open_requests > 0 else 0
        if wanted == 0 and not replicas:
            rev.state = RevisionState.RETIRED.value
    elif rev.state == RevisionState.ACTIVE.value and rev.traffic_weight > 0:
        wanted = desired_replicas(endpoint, rev_open_requests, len(replicas), now)
    else:
        # Warmed-up ACTIVE revision at 0% weight stays warm (1 replica) ready for canary traffic shift
        wanted = max(1, endpoint.min_replicas) if rev.state == RevisionState.ACTIVE.value else 0

    if wanted > len(replicas) and not _failing(endpoint, now, revision_id=rev.id):
        _spawn_replicas(db, storage, endpoint, user, rev.params, wanted - len(replicas), revision_id=rev.id)
    for job in sorted(replicas, key=lambda j: j.created_at, reverse=True)[: max(0, len(replicas) - wanted)]:
        jobs.cancel_job(db, job, now)


def _scale(
    db: Session,
    storage: Storage,
    endpoint: InferenceEndpoint,
    open_requests: list[EndpointRequest],
    now: datetime,
) -> None:
    user = db.get(User, endpoint.user_id)
    if endpoint.revisions:
        for rev in endpoint.revisions:
            if rev.state == RevisionState.RETIRED.value:
                continue
            rev_open = sum(
                1
                for req in open_requests
                if req.revision_id == rev.id
                or (req.revision_id is None and rev.traffic_weight > 0)
            )
            _scale_revision(db, storage, endpoint, user, rev, rev_open, now)
        return

    replicas = active_replicas(endpoint)
    wanted = desired_replicas(endpoint, len(open_requests), len(replicas), now)
    if wanted > len(replicas) and not _failing(endpoint, now):
        _spawn_replicas(db, storage, endpoint, user, endpoint.params, wanted - len(replicas), revision_id=None)
    for job in sorted(replicas, key=lambda j: j.created_at, reverse=True)[
        : max(0, len(replicas) - wanted)
    ]:
        jobs.cancel_job(db, job, now)


def scale_endpoints(db: Session, storage: Storage, now: datetime) -> int:
    """Reconciler step; returns how many endpoints have replicas or open requests."""
    timeout = timedelta(seconds=get_settings().endpoint_request_timeout_seconds)
    endpoints = (
        db.query(InferenceEndpoint)
        .order_by(InferenceEndpoint.created_at)
        .with_for_update(skip_locked=True)
        .all()
    )
    busy = 0
    for endpoint in endpoints:
        open_requests = _expire_requests(db, endpoint, now, timeout)
        _scale(db, storage, endpoint, open_requests, now)
        busy += bool(open_requests or active_replicas(endpoint))
    return busy
