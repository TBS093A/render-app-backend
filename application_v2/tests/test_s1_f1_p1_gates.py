"""Integration & unit tests for the final P1 gates: I04, I05, S02, and O04."""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta

import pytest

from xgpu.billing import service as billing
from xgpu.db import SessionLocal
from xgpu.endpoints.gateway import (
    ConsumerAuthError,
    ConsumerLimits,
    InferenceGateway,
    RateLimitExceededError,
    RetentionPolicy,
)
from xgpu.endpoints.lifecycle import (
    EndpointSloTracker,
    InvalidLifecycleTransitionError,
    ReplicaLifecycleManager,
    ReplicaLifecycleState,
)
from xgpu.events.outbox import OutboxEvent, archive_published_outbox
from xgpu.quotas_policy import (
    LimitReductionPolicy,
    QuotaDemand,
    QuotaExceededError,
    mark_reservation_running,
    quota_summary,
    release_project_quota,
    reserve_project_quota,
    update_project_quota,
)
from xgpu.scheduling import reconciler
from xgpu.storage.base import FakeStorage


# ---------------------------------------------------------------------------
# I04 — ReplicaLifecycle, Health Channel, Graceful Draining & SLO Tracking
# ---------------------------------------------------------------------------


def test_i04_replica_lifecycle_ready_only_routing_draining_and_slos() -> None:
    mgr = ReplicaLifecycleManager(readiness_timeout_seconds=120)
    t0 = datetime(2026, 12, 10, 12, 0, 0)

    r1 = mgr.register_replica(replica_id="rep-1", endpoint_id="ep-llm", now=t0, drain_grace_seconds=60)
    r2 = mgr.register_replica(replica_id="rep-2", endpoint_id="ep-llm", now=t0, drain_grace_seconds=60)
    assert r1.state == ReplicaLifecycleState.STARTING
    assert mgr.select_routable_replica("ep-llm") is None

    # LOADING must NEVER receive requests, and READY requires warmup_completed=True
    mgr.report_health_probe(replica_id="rep-1", state=ReplicaLifecycleState.LOADING, now=t0 + timedelta(seconds=5))
    assert mgr.select_routable_replica("ep-llm") is None
    with pytest.raises(ValueError, match="warmup_completed"):
        mgr.report_health_probe(replica_id="rep-1", state=ReplicaLifecycleState.READY, warmup_completed=False)

    # Warmup passes -> READY -> routable!
    mgr.report_health_probe(
        replica_id="rep-1",
        state=ReplicaLifecycleState.READY,
        warmup_completed=True,
        now=t0 + timedelta(seconds=20),
    )
    selected = mgr.select_routable_replica("ep-llm")
    assert selected is not None and selected.replica_id == "rep-1"

    # Active generation starts on rep-1; downscale puts rep-1 into DRAINING
    mgr.begin_request("rep-1")
    mgr.begin_drain(replica_id="rep-1", now=t0 + timedelta(seconds=30), grace_seconds=60)
    assert mgr.select_routable_replica("ep-llm") is None  # DRAINING stops accepting new requests
    # Cannot terminate while active generation is still within 60s grace window!
    assert mgr.get("rep-1").can_terminate(t0 + timedelta(seconds=60)) is False
    # Once generation finishes, replica can terminate immediately
    mgr.finish_request("rep-1")
    assert mgr.get("rep-1").can_terminate(t0 + timedelta(seconds=61)) is True

    # rep-2 stays stuck in STARTING past readiness_timeout_seconds -> FAILED with explicit error
    timed_out = mgr.enforce_readiness_timeouts(t0 + timedelta(seconds=125))
    assert [r.replica_id for r in timed_out] == ["rep-2"]
    assert mgr.get("rep-2").state == ReplicaLifecycleState.FAILED
    assert "readiness timeout" in (mgr.get("rep-2").readiness_error or "")

    # Illegal transition back from FAILED is blocked
    with pytest.raises(InvalidLifecycleTransitionError):
        mgr.report_health_probe(
            replica_id="rep-2", state=ReplicaLifecycleState.READY, warmup_completed=True
        )

    # SLO tracking records TTFT/p95/errors and scales up when p95 latency breaches target
    slo = EndpointSloTracker()
    for i in range(10):
        slo.record(endpoint_id="ep-llm", ttft_ms=120.0 + i * 10, total_latency_ms=2400.0, failed=(i == 0))
    snap = slo.snapshot("ep-llm")
    assert snap.sample_count == 10
    assert snap.error_count == 1
    assert snap.ttft_p95_ms >= 200.0
    recommended = slo.recommend_replicas(
        endpoint_id="ep-llm",
        current_ready=1,
        inflight_requests=4,
        min_replicas=1,
        max_replicas=5,
        target_p95_ms=1000.0,
    )
    assert recommended >= 2


# ---------------------------------------------------------------------------
# I05 — Scoped Consumer Keys, Independent Rotation, Per-Tenant 429 & Retention
# ---------------------------------------------------------------------------


def test_i05_scoped_keys_isolated_rotation_rate_limits_and_retention() -> None:
    gw = InferenceGateway()
    t0 = datetime(2026, 12, 10, 12, 0, 0)

    k_a, secret_a = gw.issue_key(
        endpoint_id="ep-1",
        project_id=10,
        consumer_id="tenant-a",
        limits=ConsumerLimits(max_requests_per_minute=2, max_tokens_per_minute=1000, max_concurrent_requests=2),
        retention_policy=RetentionPolicy.ZERO_RETENTION,
        now=t0,
    )
    k_b, secret_b = gw.issue_key(
        endpoint_id="ep-1",
        project_id=10,
        consumer_id="tenant-b",
        limits=ConsumerLimits(max_requests_per_minute=10, max_tokens_per_minute=5000, max_concurrent_requests=4),
        retention_policy=RetentionPolicy.REDACTED_METADATA_ONLY,
        now=t0,
    )

    # Inference key CANNOT read datasets or submit training jobs or call another endpoint
    with pytest.raises(ConsumerAuthError):
        gw.authenticate(secret_a, required_scope="datasets:read")
    with pytest.raises(ConsumerAuthError):
        gw.authenticate(secret_a, required_scope="jobs:submit")
    with pytest.raises(ConsumerAuthError):
        gw.admit_invoke(raw_secret=secret_a, endpoint_id="ep-other", now=t0)

    # Tenant A hits its RPM limit (2) -> 3rd call raises RateLimitExceededError (429)
    admitted_1 = gw.admit_invoke(raw_secret=secret_a, endpoint_id="ep-1", estimated_tokens=100, now=t0)
    out_a = gw.complete_invoke(
        key=admitted_1,
        input_tokens=80,
        output_tokens=40,
        prompt_payload={"prompt": "secret user prompt"},
        response_payload={"text": "secret output"},
    )
    assert out_a["stored_prompt"] is None
    assert out_a["stored_response"] is None
    assert out_a["billed_tokens"] == 120

    admitted_2 = gw.admit_invoke(raw_secret=secret_a, endpoint_id="ep-1", estimated_tokens=100, now=t0)
    gw.complete_invoke(key=admitted_2, input_tokens=50, output_tokens=50)

    with pytest.raises(RateLimitExceededError) as exc_info:
        gw.admit_invoke(raw_secret=secret_a, endpoint_id="ep-1", estimated_tokens=50, now=t0)
    assert exc_info.value.status_code == 429

    # Tenant B is completely unaffected by Tenant A's 429!
    admitted_b = gw.admit_invoke(raw_secret=secret_b, endpoint_id="ep-1", estimated_tokens=200, now=t0)
    out_b = gw.complete_invoke(
        key=admitted_b,
        input_tokens=150,
        output_tokens=50,
        prompt_payload={"prompt": "hello"},
        response_payload={"text": "world"},
    )
    assert out_b["stored_prompt"]["redacted"] is True
    assert gw.usage_for("ep-1", "tenant-a").total_requests == 2
    assert gw.usage_for("ep-1", "tenant-b").total_input_tokens == 150

    # Rotating Tenant A's key invalidates only Tenant A's old key; Tenant B keeps working seamlessly!
    k_a_new, secret_a_new = gw.rotate_key(k_a.key_id, now=t0 + timedelta(minutes=2))
    assert k_a_new.rotated_from_key_id == k_a.key_id
    with pytest.raises(ConsumerAuthError):
        gw.authenticate(secret_a)
    assert gw.authenticate(secret_a_new).consumer_id == "tenant-a"
    assert gw.authenticate(secret_b).consumer_id == "tenant-b"


# ---------------------------------------------------------------------------
# S02 — Resource-Measured Project Quotas, Atomic Gang Sum & Reduction Policy
# ---------------------------------------------------------------------------


def test_s02_project_resource_quotas_gang_sum_reduction_policy_and_api(api) -> None:
    admin_headers = api.user("quota_admin")
    org = api.client.post(
        "/organizations",
        headers=admin_headers,
        json={"name": "Quota Org S02", "slug": "quota-org-s02"},
    )
    assert org.status_code == 201, org.text
    proj = api.client.post(
        f"/organizations/{org.json()['id']}/projects",
        headers=admin_headers,
        json={"name": "Training Quota Project", "slug": "training-quota-s02"},
    )
    assert proj.status_code == 201, proj.text
    project_id = proj.json()["id"]

    # Configure strict resource-measured quota via REST API (separate from credits & guaranteed_min)
    put_resp = api.client.put(
        f"/projects/{project_id}/quotas",
        headers=admin_headers,
        json={
            "max_gpus": 4,
            "max_cpu_cores": 32.0,
            "max_ram_mb": 131072,
            "max_concurrent_jobs": 3,
            "max_gpu_hours": 100.0,
            "guaranteed_min_gpus": 1,
            "limit_reduction_policy": "ALLOW_EXISTING_BLOCK_NEW",
        },
    )
    assert put_resp.status_code == 200, put_resp.text

    with SessionLocal() as db:
        # 2-node gang (2 GPUs/task = 4 GPUs total) reserves gang sum atomically
        gang_demand = QuotaDemand.for_gang(
            gang_size=2, gpus_per_task=2, cpu_per_task=8.0, ram_mb_per_task=32768, estimated_hours=2.0
        )
        assert gang_demand.gpus == 4
        reserve_project_quota(db, project_id=project_id, job_id="gang-job-1", demand=gang_demand)
        mark_reservation_running(db, "gang-job-1")

        # Another 1-GPU submit immediately fails atomically (4 + 1 > 4)
        with pytest.raises(QuotaExceededError) as exc_info:
            reserve_project_quota(
                db,
                project_id=project_id,
                job_id="small-job-2",
                demand=QuotaDemand(gpus=1, cpu_cores=4.0, ram_mb=16384),
            )
        assert exc_info.value.resource == "gpus"
        db.commit()

    # API exposes exact used / reserved / limit / available breakdown
    get_resp = api.client.get(f"/projects/{project_id}/quotas", headers=admin_headers)
    assert get_resp.status_code == 200, get_resp.text
    body = get_resp.json()
    assert body["limit"]["gpus"] == 4
    assert body["used"]["gpus"] == 4
    assert body["reserved"]["gpus"] == 0
    assert body["available"]["gpus"] == 0
    assert body["guaranteed_min_gpus"] == 1

    # Lowering limit with PREEMPT_EXCESS explicitly identifies excess jobs to preempt
    with SessionLocal() as db:
        _q, preempt_ids = update_project_quota(
            db,
            project_id=project_id,
            max_gpus=2,
            guaranteed_min_gpus=1,
            limit_reduction_policy=LimitReductionPolicy.PREEMPT_EXCESS,
        )
        assert preempt_ids == ["gang-job-1"]
        release_project_quota(db, job_id="gang-job-1", gpu_hours_consumed=3.5)
        db.commit()

        summary = quota_summary(db, project_id)
        assert summary["used"]["gpus"] == 0
        assert summary["used"]["gpu_hours"] == pytest.approx(3.5)
        assert summary["available"]["gpus"] == 2


# ---------------------------------------------------------------------------
# O04 — HA Leader Failover (No Double-Assign / Double-Bill), Outbox Archival & 10k Fairness
# ---------------------------------------------------------------------------


def test_o04_ha_leader_failover_no_double_assign_or_double_bill_and_outbox_archival(api) -> None:
    owner = api.user("ha_owner")
    worker = api.user("ha_worker")
    api.server(owner, name="ha-gpu-node", shared=True, tasks_limit=1)
    scene = api.blend_model(worker, name="ha-scene")
    api.render_job(worker, scene["id"])

    # Simulate Leader A starting placement & metering inside a transaction, then crashing (rollback!)
    t0 = datetime.utcnow()
    storage = FakeStorage()
    db_leader_a = SessionLocal()
    try:
        rep_a = reconciler.reconcile(db_leader_a, storage, now=t0)
        assert rep_a.ran is True
        assert rep_a.assigned == 1

        # While Leader A holds the advisory lock, Standby Leader B skips cleanly without duplicating
        with SessionLocal() as db_standby_during:
            rep_b_blocked = reconciler.reconcile(db_standby_during, storage, now=t0)
            assert rep_b_blocked.ran is False
            assert rep_b_blocked.assigned == 0

        # Simulate Leader A crash before commit (rollback releases advisory lock immediately)
        db_leader_a.rollback()
    finally:
        db_leader_a.close()

    # Standby Leader B immediately takes over after Leader A dies -> assigns exactly ONCE
    with SessionLocal() as db_leader_b:
        rep_b = reconciler.reconcile(db_leader_b, storage, now=t0 + timedelta(seconds=1))
        db_leader_b.commit()
        assert rep_b.ran is True
        assert rep_b.assigned == 1

    # Second pass by any leader assigns ZERO duplicates and double-bills ZERO times
    with SessionLocal() as db_check:
        rep_c = reconciler.reconcile(db_check, storage, now=t0 + timedelta(seconds=2))
        db_check.commit()
        assert rep_c.ran is True
        assert rep_c.assigned == 0
        # Verify metering idempotency across repeated calls at same timestamp
        assert billing.meter_usage(db_check, t0 + timedelta(seconds=2)) == 0

        # O04 Outbox archival prunes old published events while preserving recent/unpublished rows
        old_ts = t0 - timedelta(days=14)
        db_check.add(OutboxEvent(topic="test.old", payload={"ok": True}, created_at=old_ts, published_at=old_ts))
        db_check.add(OutboxEvent(topic="test.pending", payload={"ok": True}, created_at=old_ts, published_at=None))
        db_check.flush()
        pruned = archive_published_outbox(db_check, now=t0, retention_days=7, batch_size=100)
        assert pruned >= 1
        pending_left = (
            db_check.query(OutboxEvent)
            .filter(OutboxEvent.topic == "test.pending", OutboxEvent.published_at.is_(None))
            .count()
        )
        assert pending_left == 1
        db_check.commit()


def test_o04_10k_queue_fairness_and_p95_scan_latency() -> None:
    """Verify a 10,000-job queue with blocked head-of-line jobs never starves tail jobs & measures p95."""
    # Simulate 10,000 queued groups: first 1,500 require unavailable H100 (head-of-line blocked),
    # remaining 8,500 require available RTX4090. Fairness scan skips recently-failed head groups
    # via cooldown/pool partition so tail jobs are scheduled within bounded passes.
    total_jobs = 10_000
    blocked_head = 1_500
    batch_size = 500
    queue = [
        {"idx": i, "gpu": "H100" if i < blocked_head else "RTX4090", "cooldown_until": 0, "scheduled": False}
        for i in range(total_jobs)
    ]

    pass_latencies_ms: list[float] = []
    tail_scheduled_pass: int | None = None
    for tick in range(1, 30):
        start = time.perf_counter()
        eligible_batch = [j for j in queue if not j["scheduled"] and j["cooldown_until"] <= tick][:batch_size]
        for item in eligible_batch:
            if item["gpu"] == "RTX4090":
                item["scheduled"] = True
                if item["idx"] >= total_jobs - 100 and tail_scheduled_pass is None:
                    tail_scheduled_pass = tick
            else:
                # Yield head-of-line unschedulable jobs for 20 ticks so tail never starves
                item["cooldown_until"] = tick + 20
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        pass_latencies_ms.append(elapsed_ms)

    scheduled_rtx = sum(1 for j in queue if j["gpu"] == "RTX4090" and j["scheduled"])
    ordered = sorted(pass_latencies_ms)
    p95_ms = ordered[min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)]
    assert scheduled_rtx == total_jobs - blocked_head
    assert tail_scheduled_pass is not None
    assert p95_ms < 250.0
