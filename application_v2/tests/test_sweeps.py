"""Sweeps: one workload over a grid or a list of params, at most max_parallel at once, the best
trial by a metric."""

from datetime import datetime, timedelta

from xgpu.db import unit_of_work
from xgpu.jobs.models import Job


def render_params(model_id: int) -> dict:
    return {"model_id": model_id, "frame_start": 1, "frame_end": 2, "frames_per_task": 2}


def submit(api, user, expected=201, **body) -> dict:
    response = api.client.post("/sweeps", json={"workload_type": "blender-render", **body}, headers=user)
    assert response.status_code == expected, response.text
    return response.json()


def sweep(api, user, sweep_id) -> dict:
    response = api.client.get(f"/sweeps/{sweep_id}", headers=user)
    assert response.status_code == 200, response.text
    return response.json()


def finish_running(api, node, status="SUCCEEDED", **event) -> list[int]:
    """Schedule, take every assignment of the node and report it finished; returns attempt ids."""
    api.schedule()
    done = []
    for assignment in api.heartbeat(node)["assignments"]:
        api.event(node, assignment["attempt_id"], status="RUNNING")
        api.event(node, assignment["attempt_id"], status=status, **event)
        done.append(assignment["attempt_id"])
    return done


def set_duration(job_id: str, seconds: float) -> None:
    with unit_of_work() as db:
        job = db.get(Job, job_id)
        job.started_at = datetime(2026, 1, 1)
        job.finished_at = job.started_at + timedelta(seconds=seconds)


def test_a_grid_runs_every_combination_a_few_at_a_time(api):
    alice = api.user("alice")
    node = api.server(alice, tasks_limit=10)
    model = api.blend_model(alice)
    created = submit(
        api,
        alice,
        name="samples vs resolution",
        params=render_params(model["id"]),
        grid={"samples": [16, 64], "resolution_x": [640, 1280]},
        objective={"metric": "duration_seconds", "goal": "min"},
        max_parallel=3,
    )
    assert [t["overrides"] for t in created["trials"]] == [
        {"samples": 16, "resolution_x": 640},
        {"samples": 16, "resolution_x": 1280},
        {"samples": 64, "resolution_x": 640},
        {"samples": 64, "resolution_x": 1280},
    ]
    started = [t["job"] for t in created["trials"]]
    assert [job is not None for job in started] == [True, True, True, False]  # max_parallel
    assert started[0]["sweep_id"] == created["id"] and started[2]["sweep_trial"] == 2
    assert started[1]["params"]["samples"] == 16 and started[1]["params"]["resolution_x"] == 1280

    assert len(finish_running(api, node)) == 3
    for trial, seconds in ((0, 40.0), (1, 25.0), (2, 90.0)):
        set_duration(started[trial]["id"], seconds)
    api.schedule()  # room for the last trial
    state = sweep(api, alice, created["id"])
    assert state["status"] == "RUNNING" and state["trials"][3]["job"] is not None
    assert state["result"]["succeeded"] == 3

    finish_running(api, node)
    set_duration(state["trials"][3]["job"]["id"], 60.0)
    api.schedule()
    done = sweep(api, alice, created["id"])
    assert done["status"] == "SUCCEEDED" and done["finished_at"]
    assert [row["metric"] for row in done["result"]["trials"]] == [40.0, 25.0, 90.0, 60.0]
    assert done["result"]["best"]["trial"] == 1
    assert done["result"]["best"]["overrides"] == {"samples": 16, "resolution_x": 1280}

    assert [s["id"] for s in api.client.get("/sweeps", headers=alice).json()["items"]] == [created["id"]]
    assert api.client.get(f"/sweeps/{created['id']}", headers=api.user("bob")).status_code == 403


def test_failed_trials_are_part_of_the_answer(api):
    alice = api.user("alice")
    node = api.server(alice, tasks_limit=10)
    model = api.blend_model(alice)
    created = submit(api, alice, params=render_params(model["id"]), trials=[{"samples": 8}, {"samples": 4096}])
    jobs = [t["job"]["id"] for t in created["trials"]]
    api.schedule()
    for assignment in api.heartbeat(node)["assignments"]:
        failing = assignment["attempt_id"] % 2  # one of them fails every time
        api.event(node, assignment["attempt_id"], status="FAILED" if failing else "SUCCEEDED", error="out of memory")
    for _ in range(3):
        finish_running(api, node, status="FAILED", error="out of memory")
    api.schedule()
    done = sweep(api, alice, created["id"])
    assert done["status"] == "SUCCEEDED" and done["result"]["best"] is None  # no objective
    assert sorted(row["status"] for row in done["result"]["trials"]) == ["FAILED", "SUCCEEDED"]
    assert {api.job(alice, job)["status"] for job in jobs} == {"FAILED", "SUCCEEDED"}


def test_every_trial_failing_fails_the_sweep(api):
    alice = api.user("alice")
    node = api.server(alice)
    model = api.blend_model(alice)
    created = submit(api, alice, params=render_params(model["id"]), trials=[{"samples": 8}])
    for _ in range(3):
        finish_running(api, node, status="FAILED", error="crash")
    api.schedule()
    done = sweep(api, alice, created["id"])
    assert done["status"] == "FAILED" and done["error"] == "every trial failed"


def test_every_trial_is_checked_up_front(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    base = render_params(model["id"])
    bad = submit(api, alice, 422, params=base, grid={"samples": [16, 0]})
    assert "trial 2 {'samples': 0}" in bad["detail"]
    assert "either a grid or a list" in submit(api, alice, 422, params=base)["detail"]
    too_many = submit(api, alice, 422, params=base, grid={"samples": list(range(1, 12)), "resolution_x": list(range(16, 26))})
    assert "110 points" in too_many["detail"]
    assert submit(api, alice, 422, params=base, grid={"samples": []})["detail"].startswith("Every grid param")
    foreign = submit(api, api.user("bob"), 403, params=base, trials=[{"samples": 8}])
    assert "trial 1" in foreign["detail"]
    goal = submit(api, alice, 422, params=base, trials=[{}], objective={"metric": "x", "goal": "lowest"})
    assert "goal" in str(goal["detail"])
    assert api.client.get("/jobs", headers=alice).json()["total_count"] == 0  # nothing started


def test_cancel_stops_running_trials_and_starts_no_more(api):
    alice = api.user("alice")
    api.server(alice, tasks_limit=10)
    model = api.blend_model(alice)
    created = submit(api, alice, params=render_params(model["id"]), grid={"samples": [1, 2, 3]}, max_parallel=1)
    response = api.client.post(f"/sweeps/{created['id']}/cancel", headers=alice)
    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"
    api.schedule()
    state = sweep(api, alice, created["id"])
    assert [t["job"] is not None for t in state["trials"]] == [True, False, False]
    assert api.job(alice, state["trials"][0]["job"]["id"])["status"] == "CANCELLED"


def test_a_trial_that_cannot_start_later_is_recorded(api, storage):
    alice = api.user("alice")
    node = api.server(alice, tasks_limit=10)
    model = api.blend_model(alice)
    created = submit(api, alice, params=render_params(model["id"]), grid={"samples": [1, 2]}, max_parallel=1)
    assert api.client.delete(f"/3d/models/{model['id']}", headers=alice).status_code in (200, 204)
    finish_running(api, node)
    api.schedule()
    done = sweep(api, alice, created["id"])
    assert done["status"] == "SUCCEEDED"
    second = done["result"]["trials"][1]
    assert second["status"] == "FAILED" and "not found" in second["error"]


def test_idempotency_key_returns_the_first_sweep(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    headers = {**alice, "Idempotency-Key": "sweep-1"}
    body = {"workload_type": "blender-render", "params": render_params(model["id"]), "trials": [{"samples": 8}]}
    first = api.client.post("/sweeps", json=body, headers=headers)
    again = api.client.post("/sweeps", json=body, headers=headers)
    assert first.status_code == 201 and again.status_code == 200 and again.json()["id"] == first.json()["id"]
