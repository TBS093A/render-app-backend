"""Preemption: node owners get their hardware back, higher priorities push guests out."""

from dataclasses import replace

import pytest

from xgpu import config


def admin_update(api, user_headers, **fields):
    root = api.login("root", "root-password")
    response = api.client.put(f"/admin/users/{api.user_id(user_headers)}", json=fields, headers=root)
    assert response.status_code == 200, response.text


def render(api, headers, priority=0):
    body = {
        "workload_type": "blender-render",
        "params": {"model_id": api.blend_model(headers)["id"], "frame_start": 1, "frame_end": 1},
        "priority": priority,
    }
    response = api.client.post("/jobs", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def start(api, node):
    """Schedule, take the one assignment the node gets and report it running."""
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="RUNNING")
    return assignment["attempt_id"]


def only_task(api, headers, job):
    (task,) = api.job(headers, job["id"])["tasks"]
    return task


def test_the_owner_takes_the_node_back_from_a_guest(api):
    alice, bob = api.user("alice"), api.user("bob")
    guest_job = render(api, alice)
    node = api.server(bob, shared=True)
    guest = start(api, node)

    render(api, bob)
    report = api.schedule()
    assert report.preempted == 1 and report.assigned == 1
    beat = api.heartbeat(node, running=[guest])
    assert beat["cancel"] == [guest] and len(beat["assignments"]) == 1

    task = only_task(api, alice, guest_job)
    assert task["status"] == "PENDING" and task["attempts"] == 0  # the try is not counted
    assert task["attempt_list"][0]["status"] == "PREEMPTED"


def test_a_higher_priority_pushes_a_guest_out_but_an_equal_one_waits(api):
    alice, bob, carol, dave = api.user("alice"), api.user("bob"), api.user("carol"), api.user("dave")
    admin_update(api, carol, max_priority=10)
    render(api, alice)
    node = api.server(bob, shared=True)
    start(api, node)

    render(api, dave)  # same priority: waits
    assert api.schedule().preempted == 0
    render(api, carol, priority=10)
    report = api.schedule()
    assert report.preempted == 1 and report.assigned == 1


def test_work_on_ones_own_node_is_never_preempted(api):
    bob, carol = api.user("bob"), api.user("carol")
    admin_update(api, carol, max_priority=10)
    render(api, bob)
    node = api.server(bob, shared=True)
    start(api, node)

    render(api, carol, priority=10)
    report = api.schedule()
    assert report.preempted == 0 and report.assigned == 0


def test_a_preempted_task_is_never_failed_for_it(api):
    alice, bob = api.user("alice"), api.user("bob")
    guest_job = render(api, alice)
    node = api.server(bob, shared=True)
    for _ in range(4):  # more than max_attempts (3)
        guest = start(api, node)
        owner_job = render(api, bob)
        api.schedule()
        (assignment,) = api.heartbeat(node, running=[guest])["assignments"]
        api.event(node, assignment["attempt_id"], status="SUCCEEDED")
        assert api.job(bob, owner_job["id"])["status"] == "SUCCEEDED"
    task = only_task(api, alice, guest_job)
    assert task["status"] == "PENDING" and task["attempts"] == 0


@pytest.fixture
def no_preemption(monkeypatch):
    settings = replace(config.get_settings(), preemption=False)
    monkeypatch.setattr("xgpu.scheduling.reconciler.get_settings", lambda: settings)


def test_preemption_can_be_turned_off(api, no_preemption):
    alice, bob = api.user("alice"), api.user("bob")
    render(api, alice)
    node = api.server(bob, shared=True)
    start(api, node)
    render(api, bob)
    report = api.schedule()
    assert report.preempted == 0 and report.assigned == 0
