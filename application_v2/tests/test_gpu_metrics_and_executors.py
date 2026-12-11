"""Tests for per-GPU heartbeat telemetry, node active workloads, agent status, and job executors."""

from __future__ import annotations

from xgpu.telemetry.ports import InMemoryTelemetryStore


def _agent_headers(node: dict) -> dict[str, str]:
    return node["agent"]


def test_heartbeat_ingests_per_gpu_metrics_into_servers_and_telemetry_summary(api):
    alice = api.user("alice")
    node = api.server(alice, name="gpu-rig-01")
    self_resp = api.client.put(
        "/agent/v1/self",
        headers=_agent_headers(node),
        json={
            "capabilities": ["blender-render"],
            "gpu": [
                {"index": 0, "uuid": "GPU-AAA-000", "name": "NVIDIA RTX 4090", "memory": 24576, "vendor": "nvidia"},
                {"index": 1, "uuid": "GPU-BBB-111", "name": "NVIDIA RTX 4090", "memory": 24576, "vendor": "nvidia"},
            ],
        },
    )
    assert self_resp.status_code == 200

    # Send heartbeat with rich metrics on GPU 0 and partial metrics (no temp/power) on GPU 1.
    metrics = {
        "cpu_percent": 34.5,
        "ram_percent": 52.0,
        "running_attempts": 1,
        "gpus": [
            {
                "index": 0,
                "uuid": "GPU-AAA-000",
                "name": "NVIDIA RTX 4090",
                "memory_total": 24576,
                "memory_used": 14336,
                "utilization": 87,
                "temperature_c": 68,
                "power_watts": 312.4,
            },
            {
                "index": 1,
                "uuid": "GPU-BBB-111",
                "memory_used": 512,
                "utilization": 4,
            },
        ],
    }
    resp = api.client.post(
        "/agent/v1/heartbeat",
        headers=_agent_headers(node),
        json={"running_attempt_ids": [], "metrics": metrics},
    )
    assert resp.status_code == 200

    # GET /servers and GET /servers/{id} include last_metrics + active_workloads
    listed = api.client.get("/servers", headers=alice).json()["items"]
    match = next(s for s in listed if s["id"] == node["id"])
    assert match["last_metrics"]["cpu_percent"] == 34.5
    assert len(match["last_metrics"]["gpus"]) == 2
    assert match["last_metrics"]["gpus"][0]["temperature_c"] == 68
    assert match["active_workloads"] == []

    detail = api.client.get(f"/servers/{node['id']}", headers=alice).json()
    assert detail["last_metrics"]["gpus"][0]["power_watts"] == 312.4
    assert detail["active_workloads"] == []

    # GET /telemetry/v1/hosts/{id}/summary exposes real per-GPU samples (no fabricated 0s for missing sensors)
    summary = api.client.get(f"/telemetry/v1/hosts/{node['id']}/summary", headers=alice).json()
    assert summary["metrics"]["cpu_percent"] == 34.5
    assert summary["metrics"]["ram_percent"] == 52.0
    gpu_rows = {g["device_uuid"]: g for g in summary["metrics"]["gpu"]}
    assert gpu_rows["GPU-AAA-000"]["gpu_util_pct"] == 87.0
    assert gpu_rows["GPU-AAA-000"]["memory_used_mb"] == 14336
    assert gpu_rows["GPU-AAA-000"]["memory_total_mb"] == 24576
    assert gpu_rows["GPU-AAA-000"]["temperature_c"] == 68.0
    assert gpu_rows["GPU-AAA-000"]["power_watts"] == 312.4
    assert gpu_rows["GPU-AAA-000"]["unsupported_metrics"] == []

    # GPU 1 omitted temperature & power -> must stay None and be listed in unsupported_metrics
    assert gpu_rows["GPU-BBB-111"]["device_name"] == "NVIDIA RTX 4090"
    assert gpu_rows["GPU-BBB-111"]["memory_total_mb"] == 24576
    assert gpu_rows["GPU-BBB-111"]["temperature_c"] is None
    assert gpu_rows["GPU-BBB-111"]["power_watts"] is None
    assert "temperature_c" in gpu_rows["GPU-BBB-111"]["unsupported_metrics"]
    assert "power_watts" in gpu_rows["GPU-BBB-111"]["unsupported_metrics"]

    # Even after telemetry store reset, host summary falls back to server.last_metrics cleanly
    api.client.app.state.telemetry_store = InMemoryTelemetryStore()
    fallback_summary = api.client.get(f"/telemetry/v1/hosts/{node['id']}/summary", headers=alice).json()
    assert isinstance(fallback_summary["metrics"]["gpu"], list)
    assert len(fallback_summary["metrics"]["gpu"]) == 2
    assert fallback_summary["metrics"]["gpu"][0]["device_uuid"] == "GPU-AAA-000"
    assert fallback_summary["metrics"]["gpu"][1]["temperature_c"] is None


def test_active_workloads_on_server_agent_status_and_job_executors(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice, name="workstation-4090", site="home-lab")
    self_resp = api.client.put(
        "/agent/v1/self",
        headers=_agent_headers(node),
        json={
            "capabilities": ["blender-render"],
            "site": "home-lab",
            "gpu": [
                {"index": 0, "uuid": "GPU-4090-XYZ", "name": "NVIDIA RTX 4090", "memory": 24576, "vendor": "nvidia"}
            ],
        },
    )
    assert self_resp.status_code == 200

    job = api.render_job(alice, model["id"], frame_start=1, frame_end=2, frames_per_task=2, name="hero-shot")
    assert job["executors"] == []

    report = api.schedule()
    assert report.assigned == 1

    beat = api.heartbeat(node)
    assert len(beat["assignments"]) == 1
    attempt_id = beat["assignments"][0]["attempt_id"]
    assert api.event(node, attempt_id, status="RUNNING", progress=0.45)["accepted"]

    # 1. GET /agent/v1/status (used by xgpu-desktop) returns active workload & allocated GPU UUID
    agent_status_resp = api.client.get("/agent/v1/status", headers=_agent_headers(node))
    assert agent_status_resp.status_code == 200
    agent_status = agent_status_resp.json()
    assert agent_status["server_id"] == node["id"]
    assert agent_status["name"] == "workstation-4090"
    assert agent_status["site"] == "home-lab"
    assert len(agent_status["active_workloads"]) == 1
    active = agent_status["active_workloads"][0]
    assert active["attempt_id"] == attempt_id
    assert active["job_id"] == job["id"]
    assert active["workload_type"] == "blender-render"
    assert active["status"] == "RUNNING"
    assert active["progress"] == 0.45
    assert active["allocated_gpu_uuids"] == ["GPU-4090-XYZ"]

    # 2. GET /servers/{id} and GET /servers show the active workload
    srv = api.client.get(f"/servers/{node['id']}", headers=alice).json()
    assert len(srv["active_workloads"]) == 1
    assert srv["active_workloads"][0]["job_id"] == job["id"]
    assert srv["active_workloads"][0]["allocated_gpu_uuids"] == ["GPU-4090-XYZ"]

    # 3. GET /jobs and GET /jobs/{id} expose executors + per-attempt server_name/site/gpu_uuids
    jobs_page = api.client.get("/jobs", headers=alice).json()["items"]
    listed_job = next(j for j in jobs_page if j["id"] == job["id"])
    assert len(listed_job["executors"]) == 1
    assert listed_job["executors"][0] == {
        "server_id": node["id"],
        "server_name": "workstation-4090",
        "site": "home-lab",
        "gpu_uuids": ["GPU-4090-XYZ"],
        "active": True,
    }

    job_detail = api.job(alice, job["id"])
    assert job_detail["executors"][0]["server_name"] == "workstation-4090"
    attempt_detail = job_detail["tasks"][0]["attempt_list"][0]
    assert attempt_detail["server_id"] == node["id"]
    assert attempt_detail["server_name"] == "workstation-4090"
    assert attempt_detail["server_site"] == "home-lab"
    assert attempt_detail["allocated_gpu_uuids"] == ["GPU-4090-XYZ"]

    # 4. After completion, active_workloads clears while historical executor remains visible on job
    assert api.event(node, attempt_id, status="SUCCEEDED")["accepted"]

    agent_status_after = api.client.get("/agent/v1/status", headers=_agent_headers(node)).json()
    assert agent_status_after["active_workloads"] == []

    srv_after = api.client.get(f"/servers/{node['id']}", headers=alice).json()
    assert srv_after["active_workloads"] == []

    done_job = api.job(alice, job["id"])
    assert done_job["status"] == "SUCCEEDED"
    assert done_job["executors"][0]["server_name"] == "workstation-4090"
    assert done_job["executors"][0]["active"] is False


def test_heartbeat_succeeds_when_telemetry_store_fails(api):
    alice = api.user("alice")
    node = api.server(alice, name="resilient-node")

    class FailingTelemetryStore:
        def record_gpu_samples(self, **kwargs):
            raise RuntimeError("telemetry database unavailable")

    api.client.app.state.telemetry_store = FailingTelemetryStore()
    resp = api.client.post(
        "/agent/v1/heartbeat",
        headers=_agent_headers(node),
        json={
            "running_attempt_ids": [],
            "metrics": {
                "cpu_percent": 12.0,
                "gpus": [{"index": 0, "uuid": "GPU-FAIL-000", "utilization": 50, "memory_used": 1000}],
            },
        },
    )
    assert resp.status_code == 200
    srv = api.client.get(f"/servers/{node['id']}", headers=alice).json()
    assert srv["status"] == "ONLINE"
    assert srv["last_metrics"]["cpu_percent"] == 12.0
