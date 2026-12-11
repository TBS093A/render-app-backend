"""End-to-end flows through the HTTP API: submit -> schedule -> agent heartbeat/events -> result."""

from datetime import datetime, timedelta

import pytest
from pydantic import BaseModel

from xgpu.workloads.base import Assignment, GroupSpec, Requirements, TaskSpec, Workload, register, unregister


def _run(api, server, assignment, *, progress_lines=("Fra:1",)):
    attempt_id = assignment["attempt_id"]
    assert api.event(server, attempt_id, status="RUNNING")["accepted"]
    api.event(server, attempt_id, progress=0.5, log_lines=list(progress_lines))
    return api.event(server, attempt_id, status="SUCCEEDED")


def test_blender_render_end_to_end(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice, tasks_limit=2)

    job = api.render_job(alice, model["id"], frame_start=1, frame_end=10, frames_per_task=4, name="shot-010")
    assert job["status"] == "PENDING"
    assert [t["spec"] for t in job["tasks"]] == [
        {"frame_start": 1, "frame_end": 4},
        {"frame_start": 5, "frame_end": 8},
        {"frame_start": 9, "frame_end": 10},
    ]
    assert "_model_path" not in job["params"]

    report = api.schedule()
    assert report.ran and report.assigned == 2  # tasks_limit=2

    beat = api.heartbeat(node)
    assert len(beat["assignments"]) == 2 and beat["cancel"] == []
    assert beat["tasks_limit"] == 2
    first = beat["assignments"][0]
    assert first["workload_type"] == "blender-render"
    assert first["requirements"]["gpu"] is True
    assert first["requirements"]["gpu_count"] == 1
    assert first["requirements"]["min_gpu_memory_mb"] == 0
    assert len(first["allocation"]["gpu_uuids"]) == 1
    assert first["command"][:3] == ["blender", "-b", "/work/in/scene.blend"]
    assert first["inputs"][0]["url"].endswith(model["path"] + "?signature=fake")
    assert first["outputs"]["prefix"] == f"{job['user_id']}/renders/{job['id']}/attempts/{first['attempt_id']}/"
    assert first["progress"]["pattern"] == r"Fra:(\d+)"

    # Already-delivered attempts are not delivered again while the agent reports them as running.
    assert api.heartbeat(node, running=[a["attempt_id"] for a in beat["assignments"]])["assignments"] == []

    for assignment in beat["assignments"]:
        _run(api, node, assignment)
    assert api.job(alice, job["id"])["status"] == "RUNNING"

    api.schedule()
    third = api.heartbeat(node)["assignments"]
    assert len(third) == 1
    _run(api, node, third[0])

    done = api.job(alice, job["id"])
    assert done["status"] == "SUCCEEDED"
    assert done["progress"] == 1.0
    render_id = done["result"]["render_id"]
    render = api.client.get(f"/3d/renders/{render_id}", headers=alice).json()
    assert render["name"] == "shot-010" and render["job_id"] == job["id"]

    api.relay()
    types = [payload["type"] for topic, payload in api.bus.history if topic == f"job.{job['id']}"]
    assert types[0] == "job.created" and types[-1] == "job.succeeded"
    assert "task.progress" in types


def test_lost_lease_is_retried_then_fails_the_job(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=1)

    now = datetime.utcnow()
    for attempt_no in range(1, 4):
        api.schedule(now)
        assignment = api.heartbeat(node)["assignments"]
        assert len(assignment) == 1, f"attempt {attempt_no} not assigned"
        api.event(node, assignment[0]["attempt_id"], status="RUNNING")
        # the node goes silent: jump past the lease, then let it come back for the next attempt
        now = datetime.utcnow() + timedelta(seconds=120)
        report = api.schedule(now)
        assert report.lost == 1
        if attempt_no < 3:
            # stale attempt is told to stop when the node reports it
            assert api.heartbeat(node, running=[assignment[0]["attempt_id"]])["cancel"] == [assignment[0]["attempt_id"]]
            now = datetime.utcnow()

    final = api.job(alice, job["id"])
    assert final["status"] == "FAILED"
    assert final["tasks"][0]["attempts"] == 3
    assert [a["status"] for a in final["tasks"][0]["attempt_list"]] == ["LOST", "LOST", "LOST"]


def test_failed_attempt_is_retried_on_report(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice)
    job = api.render_job(alice, model["id"])
    api.schedule()
    first = api.heartbeat(node)["assignments"][0]
    api.event(node, first["attempt_id"], status="FAILED", error="CUDA out of memory")
    assert api.job(alice, job["id"])["tasks"][0]["status"] == "PENDING"
    api.schedule()
    second = api.heartbeat(node)["assignments"][0]
    assert second["attempt_id"] != first["attempt_id"]
    _run(api, node, second)
    assert api.job(alice, job["id"])["status"] == "SUCCEEDED"


def test_cancel_stops_running_attempts(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=20, frames_per_task=10)
    api.schedule()
    running = api.heartbeat(node)["assignments"][0]["attempt_id"]
    api.event(node, running, status="RUNNING")

    response = api.client.post(f"/jobs/{job['id']}/cancel", headers=alice)
    assert response.status_code == 200
    assert response.json()["status"] == "CANCELLED"
    assert {t["status"] for t in response.json()["tasks"]} == {"CANCELLED"}

    beat = api.heartbeat(node, running=[running])
    assert beat["cancel"] == [running] and beat["assignments"] == []
    assert api.event(node, running, progress=0.9)["stop"] is True
    assert api.schedule().assigned == 0


def test_private_node_of_another_user_is_not_used_but_shared_one_is(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    bobs_private = api.server(bob, name="private")
    job = api.render_job(alice, model["id"])

    assert api.schedule().assigned == 0
    assert api.heartbeat(bobs_private)["assignments"] == []

    bobs_shared = api.server(bob, name="shared", shared=True)
    assert api.schedule().assigned == 1
    assert api.heartbeat(bobs_shared)["assignments"][0]["job_id"] == job["id"]


def test_node_without_capability_or_heartbeat_gets_nothing(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    other = api.server(alice, capabilities=("something-else",))
    api.render_job(alice, model["id"])
    assert api.schedule().assigned == 0

    node = api.server(alice, name="renderer")
    later = datetime.utcnow() + timedelta(seconds=300)  # every node is silent by then
    report = api.schedule(later)
    assert report.assigned == 0 and report.offline == 2
    assert api.heartbeat(other)["assignments"] == []
    assert api.heartbeat(node)["assignments"] == []  # back online, nothing assigned yet
    assert api.schedule().assigned == 1
    assert len(api.heartbeat(node)["assignments"]) == 1


def test_agent_cannot_touch_attempts_of_other_nodes(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice, name="a")
    intruder = api.server(alice, name="b", capabilities=())
    api.render_job(alice, model["id"])
    api.schedule()
    attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]
    response = api.client.post(
        f"/agent/v1/attempts/{attempt_id}/events", json={"status": "SUCCEEDED"}, headers=intruder["agent"]
    )
    assert response.status_code == 404
    assert api.client.post("/agent/v1/heartbeat", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401
    # a user token is not a server token
    assert api.client.post("/agent/v1/heartbeat", json={}, headers=alice).status_code == 401


def test_jobs_are_private_to_their_owner(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"])
    assert api.client.get(f"/jobs/{job['id']}", headers=bob).status_code == 403
    assert api.client.post(f"/jobs/{job['id']}/cancel", headers=bob).status_code == 403
    assert api.client.get("/jobs", headers=bob).json()["total_count"] == 0
    assert api.client.get("/jobs", headers=alice).json()["total_count"] == 1


def test_a_render_finishes_when_its_model_was_deleted_meanwhile(api):
    alice = api.user("alice")
    node = api.server(alice)
    model = api.blend_model(alice, name="gone")
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert api.client.delete(f"/3d/models/{model['id']}", headers=alice).status_code in (200, 204)
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    done = api.job(alice, job["id"])
    assert done["status"] == "SUCCEEDED"
    render = api.client.get(f"/3d/renders/{done['result']['render_id']}", headers=alice).json()
    assert render["model_id"] is None and render["name"].startswith("render-")


# --- gang scheduling (the path multi-node DDP will use) ----------------------------------------


class GangParams(BaseModel):
    size: int = 2


class GangWorkload(Workload):
    name = "test-gang"
    params_model = GangParams

    def requirements(self, params):
        return Requirements(gpu=True)

    def plan(self, params, resolved=None):
        return [GroupSpec(tasks=[TaskSpec(spec={"rank": r}) for r in range(params.size)])]

    def build_assignment(self, ctx):
        master = ctx.peers[0].server_id
        return Assignment(image="test", command=["run"], env={"MASTER_SERVER_ID": str(master)})


@pytest.fixture
def gang():
    register(GangWorkload())
    yield
    unregister("test-gang")


def test_gang_waits_for_enough_nodes_on_one_site_and_restarts_together(api, gang):
    alice = api.user("alice")
    n1 = api.server(alice, name="n1", site="lab", capabilities=("test-gang",), address="10.0.0.1")
    n2 = api.server(alice, name="n2", site="office", capabilities=("test-gang",), address="10.0.1.2")
    response = api.client.post("/jobs", json={"workload_type": "test-gang", "params": {"size": 2}}, headers=alice)
    job = response.json()

    assert api.schedule().assigned == 0  # two nodes, but on different sites
    n3 = api.server(alice, name="n3", site="lab", capabilities=("test-gang",), address="10.0.0.3")
    assert api.schedule().assigned == 2

    a1 = api.heartbeat(n1)["assignments"]
    a3 = api.heartbeat(n3)["assignments"]
    assert api.heartbeat(n2)["assignments"] == []
    assert len(a1) == len(a3) == 1
    assert {a1[0]["rank"], a3[0]["rank"]} == {0, 1}
    assert a1[0]["env"]["MASTER_SERVER_ID"] == a3[0]["env"]["MASTER_SERVER_ID"]

    # one member fails -> the whole gang is stopped and re-queued
    api.event(n1, a1[0]["attempt_id"], status="RUNNING")
    api.event(n3, a3[0]["attempt_id"], status="RUNNING")
    api.event(n1, a1[0]["attempt_id"], status="FAILED", error="NCCL timeout")
    assert api.heartbeat(n3, running=[a3[0]["attempt_id"]])["cancel"] == [a3[0]["attempt_id"]]
    detail = api.job(alice, job["id"])
    assert {t["status"] for t in detail["tasks"]} == {"PENDING"}

    assert api.schedule().assigned == 2
    for node in (n1, n3):
        for assignment in api.heartbeat(node)["assignments"]:
            api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    assert api.job(alice, job["id"])["status"] == "SUCCEEDED"
