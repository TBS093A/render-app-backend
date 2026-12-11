"""Job outputs that become catalog items (datasets, renders), shared by the workloads producing them.

- ``index_chunks``: items 0..count-1 split into tasks of ``size`` items,
- ``dataset_prefix``: where such a job writes (``<user>/datasets/<job>/``),
- ``register_dataset`` (finalize): the finished output as a sealed dataset of the job's owner,
  usable as the input of other jobs.
- ``render_prefix`` / ``register_render`` (finalize): the same for rendered images, a render of
  the 3D catalog (``<user>/renders/<job>/``).
- ``stored_metrics`` (finalize): the numbers of the metrics.json a training script wrote.
"""

from __future__ import annotations

import json
import logging
import math

from xgpu.catalog.models import Dataset, ThreeDModel, ThreeDRender

logger = logging.getLogger(__name__)

# What a training script reports (losses, steps): metrics.json at the root of its output.
METRICS_FILE = "metrics.json"
MAX_METRICS_BYTES = 64 * 1024


def index_chunks(count: int, size: int) -> list[tuple[int, int]]:
    """Inclusive (start, end) ranges covering 0..count-1, ``size`` items each (the last may be shorter)."""
    return [(start, min(start + size, count) - 1) for start in range(0, count, size)]


def dataset_prefix(job) -> str:
    return f"{job.user_id}/datasets/{job.id}/"


def register_dataset(db, job, name: str, description: str, file_count: int) -> Dataset:
    dataset = Dataset(
        user_id=job.user_id,
        name=name,
        description=description,
        path=dataset_prefix(job),
        job_id=job.id,
    )
    dataset.seal(file_count)
    db.add(dataset)
    db.flush()
    return dataset


def render_prefix(job) -> str:
    return f"{job.user_id}/renders/{job.id}/"


def register_render(db, job, model_id: int, name: str | None) -> ThreeDRender:
    """The finished output (images under ``render_prefix``) as a render of the 3D catalog."""
    model = db.get(ThreeDModel, model_id)
    render = ThreeDRender(
        user_id=job.user_id,
        model_id=model.id if model else None,  # the model may have been deleted while rendering
        job_id=job.id,
        name=name or f"{model.name if model else 'render'}-{job.id[:8]}",
        path=render_prefix(job),
    )
    db.add(render)
    db.flush()
    return render


def stored_metrics(storage, key: str) -> dict[str, float]:
    """The numbers of the metrics.json the script wrote (written by the node: untrusted, may be
    missing); {} when it cannot be read."""
    try:
        metrics = json.loads(storage.read(key, MAX_METRICS_BYTES))
    except Exception:  # missing, too large or not JSON: the job still produced its output
        logger.warning("Could not read the training metrics %s", key, exc_info=True)
        return {}
    if not isinstance(metrics, dict):
        return {}
    return {
        str(name): value
        for name, value in metrics.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    }


# --- Retry-safe per-attempt output isolation & published manifest (Review #2) --------------------

MANIFEST_FILE = "_accepted_manifest.json"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024


def attempt_output_prefix(base_prefix: str, attempt_id: int) -> str:
    """Isolated storage prefix for a single attempt so stale/late retries never overwrite accepted results."""
    base = base_prefix.rstrip("/") + "/"
    return f"{base}attempts/{attempt_id}/"


def published_manifest_key_for(user_id: int, job_id: str) -> str:
    return f"{user_id}/manifests/{job_id}/{MANIFEST_FILE}"


def published_manifest_key(job) -> str:
    return published_manifest_key_for(job.user_id, job.id)


def resolve_task_output_key(storage, base_prefix: str, task, rel_name: str) -> str:
    """Resolve a task's output key, preferring the winning attempt's isolated attempt prefix."""
    from xgpu.jobs.domain import AttemptStatus

    attempts = getattr(task, "attempt_list", None) or ()
    winner = next((a for a in reversed(attempts) if a.status == AttemptStatus.SUCCEEDED), None)
    if winner is not None:
        iso_prefix = attempt_output_prefix(base_prefix, winner.id)
        iso_key = iso_prefix + rel_name
        if iso_key in storage.list(iso_prefix):
            return iso_key
    return base_prefix.rstrip("/") + "/" + rel_name


def publish_accepted_outputs(storage, job, base_prefix: str) -> dict:
    """Publish an immutable manifest of files produced strictly by each task's SUCCEEDED attempt."""
    from xgpu.jobs.domain import AttemptStatus

    base = base_prefix.rstrip("/") + "/"
    accepted_attempts: dict[str, int] = {}
    files: list[dict] = []

    work_tasks = sorted((t for t in job.tasks if not t.is_check), key=lambda t: t.index)
    for task in work_tasks:
        winner = next((a for a in reversed(task.attempt_list) if a.status == AttemptStatus.SUCCEEDED), None)
        if winner is None:
            continue
        accepted_attempts[str(task.id)] = winner.id
        iso_prefix = attempt_output_prefix(base, winner.id)
        for key in sorted(storage.list(iso_prefix)):
            rel = key.removeprefix(iso_prefix)
            if not rel:
                continue
            files.append({"name": rel, "key": key, "attempt_id": winner.id, "task_id": task.id})

    # Legacy compatibility: if tests/workloads wrote directly into base_prefix outside attempts/<id>/,
    # include those root files ONLY when no isolated attempt files exist.
    if not files:
        attempts_root = f"{base}attempts/"
        for key in sorted(storage.list(base)):
            if key.startswith(attempts_root):
                continue
            rel = key.removeprefix(base)
            if rel:
                files.append({"name": rel, "key": key, "attempt_id": None, "task_id": None})

    manifest = {
        "version": 1,
        "job_id": job.id,
        "prefix": base,
        "accepted_attempts": accepted_attempts,
        "files": files,
    }
    storage.put_bytes(published_manifest_key(job), json.dumps(manifest, sort_keys=True).encode("utf-8"))
    return manifest


def read_published_manifest_by_ids(storage, user_id: int, job_id: str) -> dict | None:
    """Read the published accepted-outputs manifest for ``(user_id, job_id)`` if present."""
    key = published_manifest_key_for(user_id, job_id)
    try:
        raw = storage.read(key, MAX_MANIFEST_BYTES)
    except Exception:
        return None
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("files"), list):
        return None
    return parsed


def read_published_manifest(storage, job) -> dict | None:
    """Read the published accepted-outputs manifest if present; None if not yet published."""
    return read_published_manifest_by_ids(storage, job.user_id, job.id)


def append_published_manifest_entry(
    storage,
    user_id: int,
    job_id: str,
    *,
    name: str,
    key: str,
    attempt_id: int | None = None,
    task_id: int | None = None,
) -> dict | None:
    """Atomically add or update a chained accepted output (e.g. ``video/video.mp4``) in a parent manifest."""
    manifest = read_published_manifest_by_ids(storage, user_id, job_id)
    if manifest is None:
        return None
    files = [entry for entry in manifest["files"] if entry.get("name") != name]
    files.append({"name": name, "key": key, "attempt_id": attempt_id, "task_id": task_id})
    files.sort(key=lambda e: e["name"])
    manifest["files"] = files
    storage.put_bytes(
        published_manifest_key_for(user_id, job_id),
        json.dumps(manifest, sort_keys=True).encode("utf-8"),
    )
    return manifest




