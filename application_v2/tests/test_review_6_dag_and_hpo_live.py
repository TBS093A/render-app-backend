"""Integration tests for Review #6: live DAG pipelines (fan-out/fan-in + restart recovery) & adaptive HPO (TPE + ASHA)."""

from __future__ import annotations

from datetime import datetime, timedelta

from xgpu.db import SessionLocal, unit_of_work
from xgpu.jobs.models import Job
from xgpu.pipelines.models import Pipeline
from xgpu.sweeps.models import Sweep


def _finish_all(api, node, status="SUCCEEDED") -> list[dict]:
    api.schedule()
    finished = []
    for asgn in api.heartbeat(node)["assignments"]:
        api.event(node, asgn["attempt_id"], status="RUNNING")
        api.event(node, asgn["attempt_id"], status=status)
        finished.append(asgn)
    return finished


def _set_duration(job_id: str, seconds: float) -> None:
    with unit_of_work() as db:
        job = db.get(Job, job_id)
        job.started_at = datetime(2026, 6, 1, 12, 0, 0)
        job.finished_at = job.started_at + timedelta(seconds=seconds)


def test_review_6_dag_pipeline_launches_real_jobs_and_resumes_after_restart(api) -> None:
    alice = api.user("dag_owner")
    node = api.server(alice, capabilities=("blender-render", "video-encode"), tasks_limit=4)
    scene_a = api.blend_model(alice, name="scene-a")
    scene_b = api.blend_model(alice, name="scene-b")

    # 1. Cycle in DAG MUST be rejected upfront with 422
    cyclic = api.client.post(
        "/pipelines",
        headers=alice,
        json={
            "name": "bad-cycle",
            "steps": [
                {"id": "a", "workload_type": "blender-render", "params": {"model_id": scene_a["id"]}, "depends_on": ["b"]},
                {"id": "b", "workload_type": "blender-render", "params": {"model_id": scene_b["id"]}, "depends_on": ["a"]},
            ],
        },
    )
    assert cyclic.status_code == 422 and "Cycle" in cyclic.text

    # 2. Submit parallel fan-out DAG: (render_a || render_b) -> (encode_a depends on render_a, encode_b depends on render_b)
    resp = api.client.post(
        "/pipelines",
        headers=alice,
        json={
            "name": "parallel-render-dag",
            "steps": [
                {
                    "id": "render_a",
                    "workload_type": "blender-render",
                    "params": {"model_id": scene_a["id"], "frame_start": 1, "frame_end": 1},
                    "depends_on": [],
                },
                {
                    "id": "render_b",
                    "workload_type": "blender-render",
                    "params": {"model_id": scene_b["id"], "frame_start": 1, "frame_end": 1},
                    "depends_on": [],
                },
                {
                    "id": "encode_a",
                    "workload_type": "video-encode",
                    "params": {"device": "CPU", "fps": 24},
                    "depends_on": ["render_a"],
                },
                {
                    "id": "encode_b",
                    "workload_type": "video-encode",
                    "params": {"device": "CPU", "fps": 30},
                    "depends_on": ["render_b"],
                    "bindings": {"render_id": "render_b.render_id"},
                },
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["mode"] == "dag"
    steps_by_id = {s["id"]: s for s in created["steps"]}
    # Both root steps started immediately as REAL Jobs!
    assert steps_by_id["render_a"]["job"] is not None
    assert steps_by_id["render_b"]["job"] is not None
    assert steps_by_id["encode_a"]["job"] is None
    assert steps_by_id["encode_b"]["job"] is None

    # Schedule & run ONLY render_a first; leave render_b running
    api.schedule()
    assignments = api.heartbeat(node)["assignments"]
    assert len(assignments) == 2
    by_job = {a["job_id"]: a for a in assignments}
    a_ra = by_job[steps_by_id["render_a"]["job"]["id"]]
    a_rb = by_job[steps_by_id["render_b"]["job"]["id"]]

    api.event(node, a_ra["attempt_id"], status="RUNNING")
    api.storage.put(a_ra["outputs"]["prefix"] + "frame_0001.png", b"png-a")
    api.event(node, a_ra["attempt_id"], status="SUCCEEDED")

    # Simulate control-plane restart: verify persisted DB state alone resumes DAG cleanly
    with SessionLocal() as db:
        row = db.get(Pipeline, created["id"])
        assert row is not None and row.mode == "dag"

    api.schedule()  # reconciler advances DAG from PostgreSQL -> launches encode_a ONLY!
    mid = api.client.get(f"/pipelines/{created['id']}", headers=alice).json()
    mid_steps = {s["id"]: s for s in mid["steps"]}
    assert mid["status"] == "RUNNING"
    assert mid_steps["encode_a"]["job"] is not None
    assert mid_steps["encode_a"]["job"]["params"]["render_id"] == mid_steps["render_a"]["job"]["result"]["render_id"]
    assert mid_steps["encode_b"]["job"] is None  # still waiting for render_b!

    # Repeated reconciler pass after restart must NOT duplicate encode_a
    encode_a_job_id = mid_steps["encode_a"]["job"]["id"]
    api.schedule()
    mid2 = api.client.get(f"/pipelines/{created['id']}", headers=alice).json()
    assert {s["id"]: s for s in mid2["steps"]}["encode_a"]["job"]["id"] == encode_a_job_id

    # Finish render_b -> reconciler launches encode_b with explicit binding render_b.render_id
    api.event(node, a_rb["attempt_id"], status="RUNNING")
    api.storage.put(a_rb["outputs"]["prefix"] + "frame_0001.png", b"png-b")
    api.event(node, a_rb["attempt_id"], status="SUCCEEDED")
    api.schedule()

    # Run encode_a and encode_b to completion
    done_encodes = _finish_all(api, node)
    assert len(done_encodes) >= 1
    _finish_all(api, node)
    api.schedule()

    final = api.client.get(f"/pipelines/{created['id']}", headers=alice).json()
    assert final["status"] == "SUCCEEDED" and final["finished_at"] is not None
    assert final["result"]["mode"] == "dag"
    for sid in ("render_a", "render_b", "encode_a", "encode_b"):
        assert final["result"]["steps"][sid]["status"] == "SUCCEEDED"
        assert final["result"]["steps"][sid]["job_id"] is not None


def test_review_6_adaptive_hpo_runs_workers_adapts_params_and_prunes_with_asha(api) -> None:
    alice = api.user("hpo_owner")
    node = api.server(alice, capabilities=("blender-render",), tasks_limit=10)
    scene = api.blend_model(alice, name="hpo-scene")

    resp = api.client.post(
        "/sweeps",
        headers=alice,
        json={
            "name": "adaptive-tpe-hpo",
            "workload_type": "blender-render",
            "params": {"model_id": scene["id"], "frame_start": 1, "frame_end": 1},
            "search_space": [
                {"name": "samples", "kind": "int", "low": 8, "high": 64},
                {"name": "resolution_x", "kind": "categorical", "choices": [320, 640, 1280]},
            ],
            "strategy": "tpe",
            "max_trials": 5,
            "max_parallel": 2,
            "n_startup_trials": 2,
            "seed": 7,
            "pruner": {"min_step": 1, "reduction_factor": 2, "min_trials_at_rung": 2},
            "objective": {"metric": "duration_seconds", "goal": "min"},
        },
    )
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["search_config"]["strategy"] == "tpe"
    # Up to max_parallel=2 startup trials launched as REAL worker Jobs
    assert len(created["trials"]) == 2
    assert all(t["job"] is not None for t in created["trials"])

    # Run startup trials 0 and 1 on worker and give trial 0 a much better metric (5s vs 95s)
    ran1 = _finish_all(api, node)
    assert len(ran1) == 2
    _set_duration(created["trials"][0]["job"]["id"], 5.0)
    _set_duration(created["trials"][1]["job"]["id"], 95.0)
    best_startup_res = created["trials"][0]["overrides"]["resolution_x"]

    # Reconciler reads worker metrics, persists TPE state to DB, and proposes guided trials 2 & 3!
    api.schedule()
    mid = api.client.get(f"/sweeps/{created['id']}", headers=alice).json()
    assert len(mid["trials"]) == 4
    assert mid["trials"][2]["job"] is not None and mid["trials"][3]["job"] is not None
    # TPE top-quantile guided sampling selects the winning categorical value from trial 0!
    assert mid["trials"][2]["overrides"]["resolution_x"] == best_startup_res
    assert mid["trials"][3]["overrides"]["resolution_x"] == best_startup_res

    # Verify snapshot is persisted in PostgreSQL (restart-safe)
    with SessionLocal() as db:
        row = db.get(Sweep, created["id"])
        assert row is not None and row.hpo_state is not None
        assert len(row.hpo_state["trials"]) == 4

    # Start trials 2 & 3 on worker, then report intermediate metrics -> ASHA prunes the worse one!
    api.schedule()
    active_asgns = api.heartbeat(node)["assignments"]
    assert len(active_asgns) == 2
    for a in active_asgns:
        api.event(node, a["attempt_id"], status="RUNNING")

    # Trial 2 reports low intermediate loss (4.0) -> stays RUNNING; Trial 3 reports bad loss (80.0) -> PRUNED!
    m2 = api.client.post(
        f"/sweeps/{created['id']}/trials/2/metrics",
        headers=alice,
        json={"step": 1, "value": 4.0},
    )
    assert m2.status_code == 200 and m2.json()["pruned"] is False
    m3 = api.client.post(
        f"/sweeps/{created['id']}/trials/3/metrics",
        headers=alice,
        json={"step": 1, "value": 80.0},
    )
    assert m3.status_code == 200 and m3.json()["pruned"] is True and m3.json()["state"] == "PRUNED"

    # Trial 3's job was cancelled and is recorded as PRUNED (NOT FAILED!)
    pruned_job = api.job(alice, mid["trials"][3]["job"]["id"])
    assert pruned_job["status"] == "CANCELLED"

    # Complete Trial 2 on worker -> reconciler launches final Trial 4 (max_trials=5)
    t2_job_id = mid["trials"][2]["job"]["id"]
    a_t2 = next(a for a in active_asgns if a["job_id"] == t2_job_id)
    api.event(node, a_t2["attempt_id"], status="SUCCEEDED")
    _set_duration(t2_job_id, 3.5)

    api.schedule()
    before_last = api.client.get(f"/sweeps/{created['id']}", headers=alice).json()
    assert len(before_last["trials"]) == 5

    # Run Trial 4 to completion
    _finish_all(api, node)
    _set_duration(before_last["trials"][4]["job"]["id"], 4.2)
    api.schedule()

    final = api.client.get(f"/sweeps/{created['id']}", headers=alice).json()
    assert final["status"] == "SUCCEEDED"
    assert final["result"]["pruned"] == 1
    assert final["result"]["failed"] == 0
    assert final["result"]["succeeded"] == 4
    assert final["result"]["best"]["trial"] == 2
    assert final["result"]["best"]["metric"] == 3.5
    assert final["result"]["stop_reason"] == "max_trials_reached"
    statuses = [row["status"] for row in final["result"]["trials"]]
    assert statuses[3] == "PRUNED"
