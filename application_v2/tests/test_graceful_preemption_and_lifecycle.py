"""Tests for T04 (graceful preemption with checkpoint window & device lease fencing)
and S05 (NodeLifecycleState: cordon, drain, maintenance, quarantine, controlled agent shutdown)."""

from __future__ import annotations

from datetime import datetime, timedelta

from xgpu.db import SessionLocal
from xgpu.jobs.models import Attempt, DeviceLease


def _lora_job(api, headers, *, priority: int = 0) -> dict:
    model = api.ai_model(headers, ("config.json", "model.safetensors", "tokenizer.json"))
    ds = api.dataset(headers, {"train.txt": b"hello world"})
    resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "lora-finetune",
            "params": {"ai_model_id": model["id"], "dataset_id": ds["id"]},
            "priority": priority,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _render_job(api, headers, *, priority: int = 0) -> dict:
    resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "params": {"model_id": api.blend_model(headers)["id"], "frame_start": 1, "frame_end": 1},
            "priority": priority,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _active_lease_count(attempt_id: int) -> int:
    with SessionLocal() as db:
        return (
            db.query(DeviceLease)
            .filter(DeviceLease.attempt_id == attempt_id, DeviceLease.active.is_(True))
            .count()
        )


def _attempt_status(attempt_id: int) -> str:
    with SessionLocal() as db:
        return db.get(Attempt, attempt_id).status.value


# --- T04: Graceful Preemption with Checkpoint Window -------------------------------------------


def test_t04_graceful_preemption_fences_gpu_until_checkpoint_saved(api):
    alice, bob = api.user("alice"), api.user("bob")
    node = api.server(
        bob,
        shared=True,
        capabilities=("lora-finetune", "blender-render"),
        gpus=[{"name": "RTX 4090", "memory": 24576, "uuid": "GPU-T04-1"}],
    )
    guest_job = _lora_job(api, alice)
    api.schedule()
    (guest_assign,) = api.heartbeat(node)["assignments"]
    guest_id = guest_assign["attempt_id"]
    api.event(node, guest_id, status="RUNNING")
    assert _active_lease_count(guest_id) == 1

    # Owner submits urgent job -> triggers graceful CHECKPOINT_REQUESTED, NOT immediate steal
    owner_job = _render_job(api, bob)
    report1 = api.schedule()
    assert report1.assigned == 0  # owner must wait until guest checkpoints and releases fence
    assert _attempt_status(guest_id) == "CHECKPOINT_REQUESTED"
    assert _active_lease_count(guest_id) == 1  # GPU lease remains fenced!

    # Heartbeat delivers checkpoint directive (not cancel)
    beat = api.heartbeat(node, running=[guest_id])
    assert beat["cancel"] == []
    assert [c["attempt_id"] for c in beat["checkpoint"]] == [guest_id]
    assert beat["assignments"] == []

    # Agent saves checkpoint and confirms CHECKPOINT_SAVED -> lease released, task requeued
    ev = api.client.post(
        f"/agent/v1/attempts/{guest_id}/events",
        json={"status": "CHECKPOINT_SAVED"},
        headers=node["agent"],
    )
    assert ev.status_code == 200 and ev.json()["stop"] is True
    assert _attempt_status(guest_id) == "PREEMPTED"
    assert _active_lease_count(guest_id) == 0

    guest_task = api.job(alice, guest_job["id"])["tasks"][0]
    assert guest_task["status"] == "PENDING" and guest_task["attempts"] == 0

    # Now owner job is placed onto the freed GPU
    report2 = api.schedule()
    assert report2.assigned == 1
    owner_beat = api.heartbeat(node)
    assert len(owner_beat["assignments"]) == 1
    assert owner_beat["assignments"][0]["job_id"] == owner_job["id"]


def test_t04_checkpoint_deadline_expiry_hard_stops_and_releases_fence(api):
    alice, bob = api.user("alice"), api.user("bob")
    node = api.server(
        bob,
        shared=True,
        capabilities=("lora-finetune", "blender-render"),
        gpus=[{"name": "RTX 4090", "memory": 24576, "uuid": "GPU-T04-2"}],
    )
    _lora_job(api, alice)
    api.schedule()
    (guest_assign,) = api.heartbeat(node)["assignments"]
    guest_id = guest_assign["attempt_id"]
    api.event(node, guest_id, status="RUNNING")

    owner_job = _render_job(api, bob)
    api.schedule()
    assert _attempt_status(guest_id) == "CHECKPOINT_REQUESTED"

    # Simulate deadline passing without agent confirmation -> reconciler hard-stops & assigns owner
    with SessionLocal() as db:
        att = db.get(Attempt, guest_id)
        att.checkpoint_deadline_at = datetime.utcnow() - timedelta(seconds=5)
        db.commit()

    report = api.schedule()
    assert report.checkpoint_hard_stopped == 1
    assert report.assigned == 1
    assert _attempt_status(guest_id) == "PREEMPTED"
    assert _active_lease_count(guest_id) == 0

    beat = api.heartbeat(node, running=[guest_id])
    assert beat["cancel"] == [guest_id]
    assert [a["job_id"] for a in beat["assignments"]] == [owner_job["id"]]


def test_t04_victim_selection_prefers_lower_checkpoint_cost(api):
    alice, bob = api.user("alice"), api.user("bob")
    node = api.server(
        bob,
        shared=True,
        tasks_limit=2,
        capabilities=("lora-finetune", "blender-render"),
        gpus=[
            {"name": "RTX 4090", "memory": 24576, "uuid": "GPU-COST-0"},
            {"name": "RTX 4090", "memory": 24576, "uuid": "GPU-COST-1"},
        ],
    )
    _lora_job(api, alice)
    _render_job(api, alice)
    api.schedule()
    assignments = api.heartbeat(node)["assignments"]
    assert len(assignments) == 2
    by_type = {a["workload_type"]: a["attempt_id"] for a in assignments}
    for aid in by_type.values():
        api.event(node, aid, status="RUNNING")

    # Owner submits 1-GPU job: scheduler must evict stateless blender-render (cost=0) over lora-finetune!
    _render_job(api, bob)
    report = api.schedule()
    assert report.preempted == 1 and report.assigned == 1
    assert _attempt_status(by_type["blender-render"]) == "PREEMPTED"
    assert _attempt_status(by_type["lora-finetune"]) == "RUNNING"


# --- S05: Node Lifecycle State Machine (Cordon / Drain / Maintenance / Quarantine) -------------


def test_s05_cordon_blocks_new_placements_and_uncordon_restores(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("blender-render",))

    # Cordon while ONLINE
    cordoned = api.client.post(f"/servers/{node['id']}/cordon", json={"reason": "disk check"}, headers=alice)
    assert cordoned.status_code == 200
    assert cordoned.json()["status"] == "ONLINE"
    assert cordoned.json()["lifecycle_state"] == "CORDONED"

    # Pending job must NOT be placed on cordoned node
    _render_job(api, alice)
    assert api.schedule().assigned == 0

    # Uncordon restores SCHEDULABLE -> job is now placed
    uncordoned = api.client.post(f"/servers/{node['id']}/uncordon", json={}, headers=alice)
    assert uncordoned.status_code == 200
    assert uncordoned.json()["lifecycle_state"] == "SCHEDULABLE"
    assert api.schedule().assigned == 1


def test_s05_drain_checkpoints_active_jobs_and_transitions_to_maintenance(api):
    alice = api.user("alice")
    node = api.server(
        alice,
        capabilities=("lora-finetune",),
        gpus=[{"name": "RTX 4090", "memory": 24576, "uuid": "GPU-DRAIN-0"}],
    )
    _lora_job(api, alice)
    api.schedule()
    (assign,) = api.heartbeat(node)["assignments"]
    aid = assign["attempt_id"]
    api.event(node, aid, status="RUNNING")

    # Drain node with 60s grace -> enters DRAINING, attempt enters CHECKPOINT_REQUESTED
    drain = api.client.post(
        f"/servers/{node['id']}/drain",
        json={"reason": "driver upgrade", "grace_seconds": 60},
        headers=alice,
    )
    assert drain.status_code == 200
    assert drain.json()["lifecycle_state"] == "DRAINING"
    assert _attempt_status(aid) == "CHECKPOINT_REQUESTED"

    # Agent confirms checkpoint saved -> reconciler transitions DRAINING -> MAINTENANCE
    api.client.post(f"/agent/v1/attempts/{aid}/events", json={"status": "CHECKPOINT_SAVED"}, headers=node["agent"])
    report = api.schedule()
    assert report.drained_servers == 1
    srv = api.client.get(f"/servers/{node['id']}", headers=alice).json()
    assert srv["lifecycle_state"] == "MAINTENANCE"


def test_s05_quarantine_survives_heartbeats_blocks_uncordon_and_audits(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("blender-render",))

    quar = api.client.post(
        f"/servers/{node['id']}/quarantine",
        json={"reason": "XID 79 GPU fell off the bus", "drain_active": True},
        headers=alice,
    )
    assert quar.status_code == 200
    assert quar.json()["lifecycle_state"] == "QUARANTINED"

    # Agent heartbeat and PUT /self MUST NOT clear QUARANTINED
    beat = api.heartbeat(node)
    assert beat["lifecycle_state"] == "QUARANTINED"
    self_resp = api.client.put("/agent/v1/self", json={"capabilities": ["blender-render"]}, headers=node["agent"])
    assert self_resp.status_code == 200
    assert api.client.get(f"/servers/{node['id']}", headers=alice).json()["lifecycle_state"] == "QUARANTINED"

    # Normal uncordon must be rejected with 409 Conflict
    refused = api.client.post(f"/servers/{node['id']}/uncordon", json={}, headers=alice)
    assert refused.status_code == 409 and "QUARANTINED" in refused.text

    # Job cannot be scheduled onto quarantined node
    _render_job(api, alice)
    assert api.schedule().assigned == 0

    # Explicit manual unquarantine moves QUARANTINED -> CORDONED by default
    unq = api.client.post(
        f"/servers/{node['id']}/unquarantine",
        json={"reason": "GPU reseated & verified", "schedulable": False},
        headers=alice,
    )
    assert unq.status_code == 200
    assert unq.json()["lifecycle_state"] == "CORDONED"

    # Audit log recorded quarantine & unquarantine transitions
    root = api.login("root", "root-password")
    events = api.client.get("/audit/events?resource_type=server", headers=root).json()["items"]
    actions = {e["action"] for e in events}
    assert "server.lifecycle.quarantine" in actions
    assert "server.lifecycle.unquarantine" in actions


def test_s05_controlled_agent_shutdown_requests_checkpoints_instead_of_mass_fail(api):
    alice = api.user("alice")
    node = api.server(
        alice,
        capabilities=("lora-finetune",),
        gpus=[{"name": "RTX 4090", "memory": 24576, "uuid": "GPU-STOP-0"}],
    )
    _lora_job(api, alice)
    api.schedule()
    (assign,) = api.heartbeat(node)["assignments"]
    aid = assign["attempt_id"]
    api.event(node, aid, status="RUNNING")

    resp = api.client.post(
        "/agent/v1/shutdown",
        json={"grace_seconds": 45, "reason": "systemd stop"},
        headers=node["agent"],
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["lifecycle_state"] == "DRAINING"
    assert body["checkpoint_attempt_ids"] == [aid]
    assert _attempt_status(aid) == "CHECKPOINT_REQUESTED"
    assert _active_lease_count(aid) == 1
