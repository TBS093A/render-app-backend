"""Inference endpoints: the request queue, the replicas' side of it and autoscaling.

A request is PENDING until a replica's agent claims it (CLAIMED, with the replica's attempt),
then DONE or FAILED when the replica answers. The reconciler (``scale_endpoints``) puts requests
of a replica that stopped back in the queue, fails those waiting longer than
``XGPU_ENDPOINT_REQUEST_TIMEOUT`` and starts or cancels replica jobs.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from xgpu.config import get_settings
from xgpu.endpoints.models import (
    REQUEST_OPEN,
    EndpointRequest,
    InferenceEndpoint,
    RequestStatus,
)
from xgpu.identity.models import User
from xgpu.jobs import service as jobs
from xgpu.jobs.domain import ATTEMPT_ACTIVE, JOB_TERMINAL, JobStatus
from xgpu.jobs.models import Attempt, Job
from xgpu.storage.base import Storage
from xgpu.workloads.base import WorkloadError

logger = logging.getLogger(__name__)

SERVER_WORKLOAD = "inference-server"


def create_endpoint(
    db: Session, storage: Storage, user: User, name: str, params: dict, **scaling
) -> InferenceEndpoint:
    """Validated by the replica workload itself, so an endpoint never holds params its replicas reject."""
    from xgpu.workloads import get_workload

    workload = get_workload(SERVER_WORKLOAD)
    checked = workload.validate(db, user, {**params, "endpoint_id": None})
    endpoint = InferenceEndpoint(
        user_id=user.id,
        name=name,
        params=checked.model_dump(mode="json", exclude={"endpoint_id"}),
        **scaling,
    )
    db.add(endpoint)
    db.flush()
    return endpoint


def submit_request(
    db: Session, endpoint: InferenceEndpoint, data: dict, now: datetime
) -> EndpointRequest:
    request = EndpointRequest(
        endpoint_id=endpoint.id,
        input=data,
        status=RequestStatus.PENDING,
        created_at=now,
    )
    endpoint.last_request_at = now
    db.add(request)
    db.flush()
    return request


def active_replicas(endpoint: InferenceEndpoint) -> list[Job]:
    return [
        job
        for job in endpoint.replicas
        if job.status not in JOB_TERMINAL and not job.cancel_requested
    ]


def delete_endpoint(db: Session, endpoint: InferenceEndpoint, now: datetime) -> None:
    for job in active_replicas(endpoint):
        jobs.cancel_job(db, job, now)
    db.delete(endpoint)


# --- the replicas' side (agent API) -------------------------------------------------------------


def claim_requests(
    db: Session, attempt: Attempt, limit: int, now: datetime
) -> list[EndpointRequest]:
    """The oldest pending requests of the attempt's endpoint, now held by this attempt."""
    endpoint_id = attempt.task.job.endpoint_id
    if endpoint_id is None:
        return []
    found = (
        db.query(EndpointRequest)
        .filter(
            EndpointRequest.endpoint_id == endpoint_id,
            EndpointRequest.status == RequestStatus.PENDING,
        )
        .order_by(EndpointRequest.created_at)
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


def _failing(endpoint: InferenceEndpoint, now: datetime) -> bool:
    """A replica failed a moment ago (e.g. the model does not load): wait before starting another."""
    return any(
        job.status == JobStatus.FAILED
        and job.finished_at
        and now - job.finished_at < RESTART_BACKOFF
        for job in endpoint.replicas
    )


def _scale(
    db: Session,
    storage: Storage,
    endpoint: InferenceEndpoint,
    open_requests: int,
    now: datetime,
) -> None:
    replicas = active_replicas(endpoint)
    wanted = desired_replicas(endpoint, open_requests, len(replicas), now)
    if wanted > len(replicas) and not _failing(endpoint, now):
        user = db.get(User, endpoint.user_id)
        params = {**endpoint.params, "endpoint_id": endpoint.id}
        for _ in range(wanted - len(replicas)):
            try:
                with db.begin_nested():
                    jobs.submit_job(
                        db,
                        storage,
                        user,
                        SERVER_WORKLOAD,
                        params,
                        endpoint_id=endpoint.id,
                    )
            except (
                WorkloadError
            ) as exc:  # e.g. the model was deleted: the endpoint cannot serve
                logger.warning(
                    "Endpoint %s cannot start a replica: %s", endpoint.id, exc
                )
                return
    for job in sorted(replicas, key=lambda j: j.created_at, reverse=True)[
        : max(0, len(replicas) - wanted)
    ]:
        jobs.cancel_job(db, job, now)  # the newest first: the oldest have warm caches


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
        _scale(db, storage, endpoint, len(open_requests), now)
        busy += bool(open_requests or active_replicas(endpoint))
    return busy
