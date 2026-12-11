"""The live view of nodes: what each one is running now, next to its latest heartbeat sample."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.orm import Session

from xgpu.compute.models import Server
from xgpu.compute.schemas import ActiveWorkloadSchema, ServerResponseSchema
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.jobs.models import Attempt, Job, Task


def active_workloads(db: Session, server_ids: Iterable[int]) -> dict[int, list[ActiveWorkloadSchema]]:
    """The attempts each of the given nodes holds now, newest first (one query for all of them)."""
    ids = list(server_ids)
    found: dict[int, list[ActiveWorkloadSchema]] = {server_id: [] for server_id in ids}
    if not ids:
        return found
    rows = (
        db.query(Attempt, Task.index, Job.id, Job.workload_type)
        .join(Task, Task.id == Attempt.task_id)
        .join(Job, Job.id == Task.job_id)
        .filter(Attempt.server_id.in_(ids), Attempt.status.in_(ATTEMPT_ACTIVE))
        .order_by(Attempt.id.desc())
        .all()
    )
    for attempt, task_index, job_id, workload_type in rows:
        found[attempt.server_id].append(
            ActiveWorkloadSchema(
                attempt_id=attempt.id,
                job_id=job_id,
                task_index=task_index,
                workload_type=workload_type,
                status=attempt.status.value,
                progress=attempt.progress or 0.0,
                allocated_gpu_uuids=list(attempt.allocated_gpu_uuids or []),
                allocated_cpu_cores=attempt.allocated_cpu_cores or 0.0,
                allocated_ram_mb=attempt.allocated_ram_mb or 0,
            )
        )
    return found


def present_servers(db: Session, servers: list[Server]) -> list[ServerResponseSchema]:
    workloads = active_workloads(db, (server.id for server in servers))
    return [
        ServerResponseSchema.model_validate(server).model_copy(update={"active_workloads": workloads[server.id]})
        for server in servers
    ]


def present_server(db: Session, server: Server) -> ServerResponseSchema:
    return present_servers(db, [server])[0]
