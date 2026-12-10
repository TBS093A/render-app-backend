"""Integration & unit tests for Stage E3 observability, GPU hardware health, and QueryGateway (O01, O02, OBS02)."""

from __future__ import annotations

import re

from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.models import Server
from xgpu.db import unit_of_work
from xgpu.jobs.models import DeviceLease
from xgpu.telemetry.buffer import BoundedTelemetryBuffer


def _setup_project(client, user_headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post(
        "/organizations",
        json={"name": org_name, "slug": org_name.lower().replace(" ", "-")},
        headers=user_headers,
    )
    assert org.status_code in (200, 201), org.text
    org_id = org.json()["id"]
    proj = client.post(
        f"/organizations/{org_id}/projects",
        json={"name": proj_name, "slug": proj_name.lower().replace(" ", "-")},
        headers=user_headers,
    )
    assert proj.status_code in (200, 201), proj.text
    return proj.json()["id"]


def test_gpu_health_xid_correlates_attempt_and_auto_quarantines(api, client):
    """O01: Critical XID 79 / uncorrected ECC correlates with active DeviceLease.attempt_id and auto-quarantines node."""
    alice = api.user("alice")
    gpu_uuid = "GPU-deadbeef-0001-0001-0001-000000000001"
    srv = api.server(
        alice,
        name="gpu-rig-01",
        gpus=[{"uuid": gpu_uuid, "index": 0, "name": "RTX 4090", "memory": 24576}],
    )
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"], start_frame=1, end_frame=1)
    assert job["status"] == "PENDING"
    report = api.schedule()
    assert report.assigned == 1

    with unit_of_work() as db:
        lease = db.query(DeviceLease).filter(DeviceLease.server_id == srv["id"], DeviceLease.active.is_(True)).one()
        active_attempt_id = lease.attempt_id

    # Ingest critical XID 79 + ECC fault for the leased device UUID
    res = client.post(
        "/telemetry/v1/ingest/gpu-health",
        json={
            "server_id": srv["id"],
            "samples": [
                {
                    "device_uuid": gpu_uuid,
                    "device_index": 0,
                    "device_name": "RTX 4090",
                    "gpu_util_pct": 99.0,
                    "memory_used_mb": 20000,
                    "memory_total_mb": 24576,
                    "temperature_c": 81.0,
                    "power_watts": 410.0,
                    "xid_errors": [79],
                    "ecc_uncorrected": 2,
                }
            ],
        },
        headers=alice,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["quarantined"] is True
    assert body["lifecycle_state"] == NodeLifecycleState.QUARANTINED.value
    codes = {a["code"] for a in body["alerts"]}
    assert "XID_79" in codes
    assert "ECC_UNCORRECTED" in codes
    for alert in body["alerts"]:
        assert alert["device_uuid"] == gpu_uuid
        assert alert["attempt_id"] == active_attempt_id
        assert alert["severity"] == "CRITICAL"

    # Auto-quarantined node must NOT receive new placements
    job2 = api.render_job(alice, model["id"], start_frame=2, end_frame=2)
    report2 = api.schedule()
    assert report2.assigned == 0
    job2_state = client.get(f"/jobs/{job2['id']}", headers=alice).json()
    assert job2_state["status"] == "PENDING"

    # Host telemetry summary shows QUARANTINED state, GPU samples, and alerts
    summary = client.get(f"/telemetry/v1/hosts/{srv['id']}/summary", headers=alice)
    assert summary.status_code == 200, summary.text
    sdata = summary.json()
    assert sdata["lifecycle_state"] == "QUARANTINED"
    assert isinstance(sdata["metrics"]["gpu"], list)
    assert sdata["metrics"]["gpu"][0]["device_uuid"] == gpu_uuid
    assert len(sdata["alerts"]) >= 2


def test_cpu_only_host_reports_gpu_unsupported_never_zero(api, client):
    """O01 + E3: CPU-only host explicitly marks GPU metrics as 'unsupported' instead of fabricating 0."""
    bob = api.user("bob")
    srv = api.server(bob, name="cpu-only-host", gpus=[])
    with unit_of_work() as db:
        row = db.get(Server, srv["id"])
        row.gpu = []
        row.last_metrics = {"cpu_percent": 42.5, "ram_percent": 61.0}
    res = client.get(f"/telemetry/v1/hosts/{srv['id']}/summary", headers=bob)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["metrics"]["cpu_percent"] == 42.5
    assert body["metrics"]["ram_percent"] == 61.0
    assert body["metrics"]["gpu"] == "unsupported"


def test_sli_metrics_bounded_cardinality_and_trace_correlation(api, client):
    """O02: /metrics exposes bounded SLI metrics without job_id/attempt_id labels; trace API correlates spans."""
    carol = api.user("carol")
    proj_id = _setup_project(client, carol, "CarolOrg", "CarolProj")
    api.server(carol, name="sli-node", gpus=[{"uuid": "GPU-sli-0", "index": 0, "name": "L4", "memory": 24000}])
    model = api.blend_model(carol)
    api.render_job(carol, model["id"], start_frame=1, end_frame=1)
    api.schedule()

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    text = metrics_resp.text
    for metric_name in (
        "xgpu_scheduler_pass_duration_seconds",
        "xgpu_queue_wait_seconds",
        "xgpu_pending_groups_by_reason",
        "xgpu_attempt_retries_total",
        "xgpu_inference_ttft_seconds",
        "xgpu_telemetry_buffer_dropped_total",
    ):
        assert metric_name in text, f"Missing SLI metric {metric_name}"

    # Verify zero high-cardinality job_id / attempt_id labels in Prometheus exposition
    for line in text.splitlines():
        if line.startswith("xgpu_"):
            assert not re.search(r'\b(job_id|attempt_id|task_id)=', line), f"High-cardinality label leaked: {line}"

    # End-to-end trace lookup: submit -> scheduler -> agent
    trace_id = "trace-e2e-abc123"
    spans_to_ingest = [
        {"trace_id": trace_id, "span_id": "s1", "parent_span_id": None, "service": "xgpu-api", "name": "job.submit", "project_id": proj_id, "duration_ms": 12.4},
        {"trace_id": trace_id, "span_id": "s2", "parent_span_id": "s1", "service": "xgpu-scheduler", "name": "reconcile.assign", "project_id": proj_id, "duration_ms": 4.2},
        {"trace_id": trace_id, "span_id": "s3", "parent_span_id": "s2", "service": "xgpu-agent", "name": "attempt.execute", "project_id": proj_id, "duration_ms": 340.0},
    ]
    for sp in spans_to_ingest:
        r = client.post("/telemetry/v1/ingest/traces", json=sp, headers=carol)
        assert r.status_code == 201, r.text

    trace_res = client.get(f"/telemetry/v1/traces/{trace_id}", params={"project_id": proj_id}, headers=carol)
    assert trace_res.status_code == 200, trace_res.text
    services = [s["service"] for s in trace_res.json()["spans"]]
    assert services == ["xgpu-api", "xgpu-scheduler", "xgpu-agent"]


def test_query_gateway_tenant_isolation_and_multiline_traceback_redaction(api, client):
    """OBS02: Project A cannot read Project B telemetry even with spoofed X-Tenant-Id/X-Scope-OrgID headers."""
    alice = api.user("tenant_a")
    bob = api.user("tenant_b")
    proj_a = _setup_project(client, alice, "OrgA", "ProjA")
    proj_b = _setup_project(client, bob, "OrgB", "ProjB")

    multiline_tb = (
        "Traceback (most recent call last):\n"
        '  File "train.py", line 42, in main\n'
        "RuntimeError: failed with token=sk-live-secret-999"
    )
    ingest_log = client.post(
        "/telemetry/v1/ingest/logs",
        json={
            "project_id": proj_b,
            "source": "xgpu-agent",
            "level": "ERROR",
            "message": multiline_tb,
            "trace_id": "trace-proj-b",
            "operation_id": "op-b-1",
            "redact_values": ["sk-live-secret-999"],
        },
        headers=bob,
    )
    assert ingest_log.status_code == 201, ingest_log.text
    saved = ingest_log.json()
    assert "Traceback (most recent call last):\n" in saved["message"]
    assert "sk-live-secret-999" not in saved["message"]

    # Bob reads his own project's multiline traceback cleanly
    bob_logs = client.get("/telemetry/v1/logs", params={"project_id": proj_b, "operation_id": "op-b-1"}, headers=bob)
    assert bob_logs.status_code == 200
    assert len(bob_logs.json()["items"]) == 1
    assert "\n" in bob_logs.json()["items"][0]["message"]

    # Alice attempts to query Project B directly -> 403
    spoofed_headers = {**alice, "X-Tenant-Id": str(proj_b), "X-Scope-OrgID": str(proj_b)}
    cross_logs = client.get("/telemetry/v1/logs", params={"project_id": proj_b}, headers=spoofed_headers)
    assert cross_logs.status_code == 403

    # Alice queries her own Project A while spoofing X-Tenant-Id/X-Scope-OrgID -> MUST get 0 Project B logs
    own_logs = client.get("/telemetry/v1/logs", params={"project_id": proj_a}, headers=spoofed_headers)
    assert own_logs.status_code == 200
    assert own_logs.json()["items"] == []

    # Same tenant isolation for traces
    client.post(
        "/telemetry/v1/ingest/traces",
        json={
            "trace_id": "trace-secret-b",
            "span_id": "sb1",
            "service": "xgpu-agent",
            "name": "secret.run",
            "project_id": proj_b,
        },
        headers=bob,
    )
    assert client.get("/telemetry/v1/traces/trace-secret-b", params={"project_id": proj_b}, headers=spoofed_headers).status_code == 403
    assert client.get("/telemetry/v1/traces/trace-secret-b", params={"project_id": proj_a}, headers=spoofed_headers).json()["spans"] == []


def test_bounded_telemetry_buffer_outage_fifo_flush_and_overflow_metering():
    """OBS02: Bounded buffer stores items during outage, counts drops on overflow, and flushes FIFO on reconnect."""
    buf = BoundedTelemetryBuffer(max_items=3, max_bytes=4096, stream="logs")
    assert buf.push({"seq": 1}) is True
    assert buf.push({"seq": 2}) is True
    assert buf.push({"seq": 3}) is True
    assert buf.dropped_count == 0

    # Outage continues -> overflow evicts oldest and increments dropped_count
    assert buf.push({"seq": 4}) is False
    assert buf.push({"seq": 5}) is False
    assert buf.dropped_count == 2
    assert len(buf) == 3

    # Partial outage: sink offline -> buffer retains items
    received: list[dict] = []
    stats_offline = buf.flush(lambda item: False)
    assert stats_offline.flushed == 0
    assert stats_offline.remaining == 3

    # Reconnect: sink online -> flushes surviving items in strict FIFO order
    def online_sink(item: dict) -> bool:
        received.append(item)
        return True

    stats_online = buf.flush(online_sink)
    assert stats_online.flushed == 3
    assert stats_online.remaining == 0
    assert stats_online.dropped_total == 2
    assert [r["seq"] for r in received] == [3, 4, 5]
