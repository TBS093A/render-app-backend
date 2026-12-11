"""Shared runtime state helpers for compute nodes: active workloads & heartbeat GPU telemetry.

Kept in its own leaf module so ``compute``, ``agent``, and ``telemetry`` can share one DRY
implementation without circular imports or N+1 queries.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from xgpu.compute.models import Server
from xgpu.compute.schemas import ActiveWorkloadSchema
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.jobs.models import Attempt, Job, Task
from xgpu.telemetry.gpu_health import DeviceHealthSample


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(parsed) or math.isinf(parsed):
        return None
    return parsed


def _coerce_int(value: Any) -> int | None:
    parsed = _coerce_float(value)
    return int(round(parsed)) if parsed is not None else None


def _inventory_lookup(server: Server) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    by_uuid: dict[str, dict[str, Any]] = {}
    by_index: dict[int, dict[str, Any]] = {}
    raw_gpu = server.gpu
    if not isinstance(raw_gpu, list):
        return by_uuid, by_index
    for idx, entry in enumerate(raw_gpu):
        if not isinstance(entry, dict):
            continue
        uuid = entry.get("uuid")
        if isinstance(uuid, str) and uuid:
            by_uuid[uuid] = entry
        raw_index = _coerce_int(entry.get("index"))
        by_index[raw_index if raw_index is not None else idx] = entry
    return by_uuid, by_index


def extract_gpu_samples_from_metrics(
    server: Server,
    metrics: dict[str, Any] | None,
    *,
    sampled_at: datetime | None = None,
) -> list[DeviceHealthSample]:
    """Convert agent heartbeat ``metrics["gpus"]`` into ``DeviceHealthSample`` records.

    Never fabricates zero values for missing sensors: unavailable fields remain ``None`` and are
    listed explicitly in ``unsupported_metrics``.
    """
    if not isinstance(metrics, dict):
        return []
    raw_gpus = metrics.get("gpus")
    if not isinstance(raw_gpus, list) or not raw_gpus:
        return []

    by_uuid, by_index = _inventory_lookup(server)
    ts = sampled_at or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)

    samples: list[DeviceHealthSample] = []
    for pos, entry in enumerate(raw_gpus):
        if not isinstance(entry, dict):
            continue
        raw_index = _coerce_int(entry.get("index"))
        device_index = raw_index if raw_index is not None else pos
        raw_uuid = entry.get("uuid")
        inv = (
            by_uuid.get(raw_uuid)
            if isinstance(raw_uuid, str) and raw_uuid
            else None
        ) or by_index.get(device_index, {})
        device_uuid = (
            raw_uuid
            if isinstance(raw_uuid, str) and raw_uuid
            else (inv.get("uuid") if isinstance(inv.get("uuid"), str) and inv.get("uuid") else f"gpu-{device_index}")
        )
        device_name = str(entry.get("name") or inv.get("name") or "GPU")

        util = _coerce_float(entry.get("utilization"))
        if util is None:
            util = _coerce_float(entry.get("gpu_util_pct"))
        mem_used = _coerce_int(entry.get("memory_used"))
        if mem_used is None:
            mem_used = _coerce_int(entry.get("memory_used_mb"))
        mem_total = _coerce_int(entry.get("memory_total"))
        if mem_total is None:
            mem_total = _coerce_int(entry.get("memory_total_mb"))
        if mem_total is None:
            mem_total = _coerce_int(entry.get("memory"))
        if mem_total is None:
            mem_total = _coerce_int(inv.get("memory"))
        temp_c = _coerce_float(entry.get("temperature_c"))
        power_w = _coerce_float(entry.get("power_watts"))

        unsupported: list[str] = []
        if util is None:
            unsupported.append("gpu_util_pct")
        if mem_used is None:
            unsupported.append("memory_used_mb")
        if temp_c is None:
            unsupported.append("temperature_c")
        if power_w is None:
            unsupported.append("power_watts")

        samples.append(
            DeviceHealthSample(
                device_uuid=device_uuid,
                device_index=device_index,
                device_name=device_name,
                gpu_util_pct=util,
                memory_used_mb=mem_used,
                memory_total_mb=mem_total,
                temperature_c=temp_c,
                power_watts=power_w,
                unsupported_metrics=tuple(unsupported),
                sampled_at=ts,
            )
        )
    return samples


def fetch_active_workloads_by_server(
    db: Session,
    server_ids: list[int],
) -> dict[int, list[ActiveWorkloadSchema]]:
    """Batch-load every active attempt running on ``server_ids`` in one SQL query (zero N+1)."""
    if not server_ids:
        return {}
    rows = (
        db.query(Attempt, Task, Job)
        .join(Task, Task.id == Attempt.task_id)
        .join(Job, Job.id == Task.job_id)
        .filter(
            Attempt.server_id.in_(server_ids),
            Attempt.status.in_(list(ATTEMPT_ACTIVE)),
        )
        .order_by(Attempt.id)
        .all()
    )
    by_server: dict[int, list[ActiveWorkloadSchema]] = {sid: [] for sid in server_ids}
    for attempt, task, job in rows:
        if attempt.server_id is None:
            continue
        status_str = attempt.status.value if hasattr(attempt.status, "value") else str(attempt.status)
        by_server.setdefault(attempt.server_id, []).append(
            ActiveWorkloadSchema(
                attempt_id=attempt.id,
                job_id=job.id,
                task_id=task.id,
                task_index=task.index,
                workload_type=job.workload_type,
                status=status_str,
                progress=round(float(attempt.progress or 0.0), 4),
                assigned_at=attempt.assigned_at,
                started_at=attempt.started_at,
                allocated_gpu_uuids=list(attempt.allocated_gpu_uuids or []),
                allocated_cpu_cores=float(attempt.allocated_cpu_cores or 0.0),
                allocated_ram_mb=int(attempt.allocated_ram_mb or 0),
            )
        )
    return by_server
