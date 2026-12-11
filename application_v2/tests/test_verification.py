"""Result verification: work done on other users' nodes is re-done (in part) on a third node,
and the verdict moves the node's reputation and, when the results disagree, the task."""

from __future__ import annotations

import io
import random
from types import SimpleNamespace

import pytest
from PIL import Image

from xgpu.compute.models import reputation
from xgpu.db import SessionLocal
from xgpu.jobs.models import Task
from xgpu.scheduling.placement import Candidate, Constraints, eligible, place_group
from xgpu.verification.images import TOLERANCE, disagreement, mean_difference
from xgpu.verification.sampling import check_chance
from xgpu.workloads.base import Requirements


def png(color=(120, 80, 40), size=(32, 32), noise: int = 0, seed: int = 1) -> bytes:
    image = Image.new("RGB", size, color)
    if noise:
        rng = random.Random(seed)
        pixels = image.load()
        for x in range(size[0]):
            for y in range(size[1]):
                pixels[x, y] = tuple(max(0, min(255, c + rng.randint(-noise, noise))) for c in color)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


# --- units -------------------------------------------------------------------------------------


def test_reputation_starts_even_and_follows_the_record():
    assert reputation(0, 0) == 0.5
    assert reputation(8, 0) == 0.9
    assert reputation(0, 1) == pytest.approx(1 / 3)


def test_check_chance_probation_then_by_record():
    def server(passed, failed):
        return SimpleNamespace(checks=passed + failed, reputation=reputation(passed, failed))

    assert check_chance(server(4, 0), rate=0.1, probation=5) == 1.0
    assert check_chance(server(98, 0), rate=0.1, probation=5) == 0.1  # trusted: the base rate
    assert check_chance(server(4, 4), rate=0.1, probation=5) == 0.5  # worse record, checked more


def test_frame_comparison_tolerates_render_noise_only():
    frame = png()
    assert mean_difference(frame, frame) == 0.0
    assert disagreement(frame, png(noise=3)) is None  # another GPU, same scene
    assert mean_difference(frame, png(noise=3)) < TOLERANCE
    assert "differ" in disagreement(frame, png(color=(0, 0, 0)))  # black / other scene
    assert mean_difference(frame, png(size=(16, 16))) == 1.0


def node(server_id, owner, *, reputation=0.5):
    return Candidate(
        server_id=server_id,
        owner_id=owner,
        site="a",
        is_shared=True,
        capabilities=frozenset({"w"}),
        free_slots=1,
        active=0,
        gpu_memory_mb=8_000,
        reputation=reputation,
    )


def test_constraints_exclude_nodes_and_owners_and_untrusted_nodes():
    kwargs = {"user_id": 1, "workload": "w", "req": Requirements(gpu=True)}
    assert not eligible(node(1, 2), **kwargs, limits=Constraints(exclude_servers=frozenset({1})))
    assert not eligible(node(1, 2), **kwargs, limits=Constraints(exclude_owners=frozenset({2})))
    assert not eligible(node(1, 2, reputation=0.2), **kwargs, limits=Constraints(min_reputation=0.3))
    assert eligible(node(1, 1, reputation=0.2), **kwargs, limits=Constraints(min_reputation=0.3))  # own node


def test_better_record_wins_among_other_users_nodes():
    honest, doubtful = node(1, 2, reputation=0.9), node(2, 3, reputation=0.4)
    assert place_group([doubtful, honest], size=1, user_id=1, workload="w", req=Requirements()) == [honest]


# --- flows through the API -------------------------------------------------------------------


def _run(api, server, assignment, status="SUCCEEDED"):
    attempt_id = assignment["attempt_id"]
    api.event(server, attempt_id, status="RUNNING")
    return api.event(server, attempt_id, status=status)


class Farm:
    """alice renders on bob's shared node; carol's shared node checks bob's work."""

    def __init__(self, api, **params):
        self.api = api
        self.alice = api.user("alice")
        self.bob = api.user("bob")
        self.carol = api.user("carol")
        model = api.blend_model(self.alice)
        self.bob_node = api.server(self.bob, name="bob-node", shared=True)
        self.job = api.render_job(self.alice, model["id"], frame_start=1, frame_end=1, **params)
        self.renders = f"{self.job['user_id']}/renders/{self.job['id']}/"

    def render_on_bob(self, frame: bytes | None):
        self.api.schedule()
        (assignment,) = self.api.heartbeat(self.bob_node)["assignments"]
        if frame is not None:
            self.api.storage.put(self.renders + "frame_0001.png", frame)
        _run(self.api, self.bob_node, assignment)
        return assignment

    def add_carol(self):
        self.carol_node = self.api.server(self.carol, name="carol-node", shared=True)

    def check_on_carol(self, frame: bytes | None):
        self.api.schedule()
        (assignment,) = self.api.heartbeat(self.carol_node)["assignments"]
        if frame is not None:
            self.api.storage.put(assignment["outputs"]["prefix"] + "frame_0001.png", frame)
        _run(self.api, self.carol_node, assignment)
        return assignment

    def details(self):
        return self.api.job(self.alice, self.job["id"])

    def work_task(self):
        return next(t for t in self.details()["tasks"] if t["verifies_task_id"] is None)

    def server(self, headers, server):
        return self.api.client.get(f"/servers/{server['id']}", headers=headers).json()


def test_own_node_is_trusted(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    own = api.server(alice)
    job = api.render_job(alice, model["id"])
    api.schedule()
    (assignment,) = api.heartbeat(own)["assignments"]
    _run(api, own, assignment)

    done = api.job(alice, job["id"])
    assert done["status"] == "SUCCEEDED"
    assert [t["verification"] for t in done["tasks"]] == ["SKIPPED"]


def test_agreeing_check_passes_and_builds_reputation(api):
    farm = Farm(api)
    frame = png()
    farm.render_on_bob(frame)

    details = farm.details()
    assert details["status"] == "RUNNING"  # waits for the verdict
    assert details["progress"] == 1.0  # the check is not part of the progress
    work, check = details["tasks"]
    assert work["verification"] == "PENDING"
    assert check["verifies_task_id"] == work["id"]
    assert check["spec"] == {"frame_start": 1, "frame_end": 1}

    api.schedule()
    assert api.heartbeat(farm.bob_node)["assignments"] == []  # bob never checks his own work

    farm.add_carol()
    assignment = farm.check_on_carol(png(noise=3))
    check_prefix = f"{farm.job['user_id']}/checks/{farm.job['id']}/{check['id']}/"
    assert assignment["outputs"]["prefix"] == check_prefix
    assert farm.details()["status"] == "RUNNING"

    report = api.schedule()
    assert report.judged == 1
    done = farm.details()
    assert done["status"] == "SUCCEEDED" and done["result"]["frames"] == 1
    assert farm.work_task()["verification"] == "PASSED"
    assert api.storage.list(check_prefix) == []  # check output is not kept
    assert api.storage.list(farm.renders) == [farm.renders + "frame_0001.png"]

    bob = farm.server(farm.bob, farm.bob_node)
    assert (bob["checks_passed"], bob["checks_failed"]) == (1, 0)
    assert bob["reputation"] == pytest.approx(2 / 3)
    assert farm.server(farm.carol, farm.carol_node)["checks_passed"] == 1

    api.relay()
    events = {p["type"]: p for topic, p in api.bus.history if topic == f"job.{farm.job['id']}"}
    assert "task.verified" in events
    planned = events["task.check_planned"]
    assert planned["task_id"] == work["id"]
    assert planned["check_task"]["id"] == check["id"] and planned["check_task"]["spec"] == check["spec"]


def test_disagreeing_check_rejects_the_result_and_reruns_elsewhere(api):
    farm = Farm(api)
    first = farm.render_on_bob(png(color=(0, 0, 0)))  # bob cheats: a black frame
    farm.add_carol()
    farm.check_on_carol(png())

    api.schedule()
    details = farm.details()
    assert details["status"] == "RUNNING"
    work = farm.work_task()
    assert work["status"] in {"PENDING", "ASSIGNED"}
    assert work["verification"] == "FAILED"
    rejected = next(a for a in work["attempt_list"] if a["id"] == first["attempt_id"])
    assert rejected["status"] == "REJECTED" and "rejected by a check" in rejected["error"]

    bob = farm.server(farm.bob, farm.bob_node)
    assert (bob["checks_passed"], bob["checks_failed"]) == (0, 1)

    # The rerun never goes back to bob; carol takes it, and her result is checked again for sure.
    assert api.heartbeat(farm.bob_node)["assignments"] == []
    api.schedule()
    (rerun,) = api.heartbeat(farm.carol_node)["assignments"]
    assert rerun["outputs"]["prefix"] == f"{farm.renders}attempts/{rerun['attempt_id']}/"
    api.storage.put(rerun["outputs"]["prefix"] + "frame_0001.png", png())
    _run(api, farm.carol_node, rerun)
    assert farm.work_task()["verification"] == "PENDING"
    assert len(farm.details()["tasks"]) == 3  # work + two checks

    api.relay()
    types = [p["type"] for topic, p in api.bus.history if topic == f"job.{farm.job['id']}"]
    assert "task.rejected" in types


def test_rejected_result_without_attempts_left_fails_the_job(api):
    farm = Farm(api)
    farm.render_on_bob(png(color=(0, 0, 0)))
    with SessionLocal() as db:  # the task already used its retries
        task = db.get(Task, farm.work_task()["id"])
        task.attempts = task.max_attempts
        db.commit()
    farm.add_carol()
    farm.check_on_carol(png())

    api.schedule()
    details = farm.details()
    assert details["status"] == "FAILED"
    assert "rejected by a check" in details["error"]


def test_missing_check_output_is_inconclusive(api):
    farm = Farm(api)
    farm.render_on_bob(png())
    farm.add_carol()
    farm.check_on_carol(None)  # carol uploaded nothing

    api.schedule()
    assert farm.details()["status"] == "SUCCEEDED"
    assert farm.work_task()["verification"] == "INCONCLUSIVE"
    for headers, server in ((farm.bob, farm.bob_node), (farm.carol, farm.carol_node)):
        record = farm.server(headers, server)
        assert (record["checks_passed"], record["checks_failed"]) == (0, 0)
    api.relay()
    events = {p["type"]: p for topic, p in api.bus.history if topic == f"job.{farm.job['id']}"}
    assert "frame_0001.png" in events["task.check_inconclusive"]["reason"]


def test_exr_frames_are_not_checked(api):
    farm = Farm(api, output_format="OPEN_EXR")
    farm.render_on_bob(None)
    details = farm.details()
    assert details["status"] == "SUCCEEDED"
    assert [t["verification"] for t in details["tasks"]] == ["SKIPPED"]
