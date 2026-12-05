"""Job outputs that become datasets, shared by every workload that produces one.

- ``index_chunks``: items 0..count-1 split into tasks of ``size`` items,
- ``dataset_prefix``: where such a job writes (``<user>/datasets/<job>/``),
- ``register_dataset`` (finalize): the finished output as a sealed dataset of the job's owner,
  usable as the input of other jobs.
"""

from __future__ import annotations

from xgpu.catalog.models import Dataset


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
