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


