"""Quotas: who may raise priority, how many tasks a user runs on other users' nodes."""

from dataclasses import replace

import pytest

from xgpu import config


@pytest.fixture
def guest_limit(monkeypatch):
    settings = replace(config.get_settings(), max_guest_tasks=1)
    monkeypatch.setattr("xgpu.quotas.get_settings", lambda: settings)


def render(api, headers, priority=0, frames=1):
    body = {
        "workload_type": "blender-render",
        "params": {"model_id": api.blend_model(headers)["id"], "frame_start": 1, "frame_end": frames, "frames_per_task": 1},
        "priority": priority,
    }
    return api.client.post("/jobs", json=body, headers=headers)


def admin_update(api, user_headers, **fields):
    root = api.login("root", "root-password")
    user_id = api.client.get("/users/me", headers=user_headers).json()["id"]
    response = api.client.put(f"/admin/users/{user_id}", json=fields, headers=root)
    assert response.status_code == 200, response.text


def test_users_may_lower_priority_but_not_raise_it(api):
    alice = api.user("alice")
    assert render(api, alice, priority=-10).status_code == 201
    response = render(api, alice, priority=5)
    assert response.status_code == 403 and "above your limit (0)" in response.text


def test_pro_users_and_overrides_raise_the_limit(api):
    alice, bob = api.user("alice"), api.user("bob")
    admin_update(api, alice, role="PRO_USER")
    assert render(api, alice, priority=50).status_code == 201
    assert render(api, alice, priority=51).status_code == 403
    admin_update(api, bob, max_priority=80)
    assert render(api, bob, priority=80).status_code == 201


def test_admins_may_use_any_priority(api):
    assert render(api, api.login("root", "root-password"), priority=100).status_code == 201


def test_sweeps_and_pipelines_check_priority_too(api):
    alice = api.user("alice")
    params = {"model_id": api.blend_model(alice)["id"], "frame_start": 1, "frame_end": 1}
    sweep = {"workload_type": "blender-render", "params": params, "grid": {"samples": [1, 2]}, "priority": 9}
    assert api.client.post("/sweeps", json=sweep, headers=alice).status_code == 403
    pipeline = {"steps": [{"workload_type": "blender-render", "params": params}], "priority": 9}
    assert api.client.post("/pipelines", json=pipeline, headers=alice).status_code == 403


def test_guest_tasks_are_capped_but_own_nodes_are_not(api, guest_limit):
    alice, bob = api.user("alice"), api.user("bob")
    assert render(api, alice, frames=3).status_code == 201
    shared = api.server(bob, shared=True, tasks_limit=3)
    api.schedule()
    assert len(api.heartbeat(shared)["assignments"]) == 1  # XGPU_MAX_GUEST_TASKS=1
    own = api.server(alice, tasks_limit=3)
    api.schedule()
    assert len(api.heartbeat(own)["assignments"]) == 2


def test_a_per_user_guest_limit_overrides_the_default(api, guest_limit):
    alice, bob = api.user("alice"), api.user("bob")
    admin_update(api, alice, max_guest_tasks=0)  # 0: unlimited for her
    assert render(api, alice, frames=3).status_code == 201
    shared = api.server(bob, shared=True, tasks_limit=3)
    api.schedule()
    assert len(api.heartbeat(shared)["assignments"]) == 3
