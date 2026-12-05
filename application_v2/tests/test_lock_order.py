"""Two nodes reporting on two attempts of one job at the same time: the second waits for the job
instead of deadlocking (a failing attempt can fail the job and cancel the other attempt)."""

from __future__ import annotations

import threading
from datetime import datetime

from xgpu.db import SessionLocal
from xgpu.jobs import service


def test_reports_on_one_job_are_serialized_by_the_job_row(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    first_node, second_node = api.server(alice, name="a"), api.server(alice, name="b")
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=2, frames_per_task=1)
    api.schedule()
    (first,) = api.heartbeat(first_node)["assignments"]
    (second,) = api.heartbeat(second_node)["assignments"]

    holder = SessionLocal()
    attempt = service.lock_attempt(holder, first["attempt_id"])
    attempt.task.attempts = attempt.task.max_attempts  # out of retries: failing it fails the job
    done = threading.Event()
    seen = {}

    def other_node_reports():
        with SessionLocal() as db:
            other = service.lock_attempt(db, second["attempt_id"])  # waits for the job row
            seen["status"] = other.status.value
            db.commit()
        done.set()

    worker = threading.Thread(target=other_node_reports)
    worker.start()
    assert not done.wait(0.5), "the second report must wait for the job"

    service.fail_attempt(holder, api.storage, attempt, datetime.utcnow(), "boom")  # fails the job, cancels the other
    holder.commit()
    holder.close()
    worker.join(10)
    assert done.is_set()
    assert seen["status"] == "CANCELLED"  # sees the outcome, does not deadlock
    assert api.job(alice, job["id"])["status"] == "FAILED"
