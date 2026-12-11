"""A node's live view: its latest heartbeat sample and the attempts it runs now."""

SAMPLE = {
    "cpu_percent": 23.7,
    "ram_percent": 71.2,
    "running_attempts": 1,
    "gpus": [{"index": 0, "uuid": "GPU-x", "name": "GTX 960M", "memory_total": 4096, "memory_used": 1475, "utilization": 37}],
}


def _beat(api, node, running=(), metrics=None):
    body = {"running_attempt_ids": list(running), "metrics": metrics}
    response = api.client.post("/agent/v1/heartbeat", json=body, headers=node["agent"])
    assert response.status_code == 200, response.text
    return response.json()


def _listed(api, headers, node) -> dict:
    page = api.client.get("/servers", headers=headers).json()
    return next(s for s in page["items"] if s["id"] == node["id"])


def test_the_node_shows_its_heartbeat_sample_and_the_attempt_it_runs(api):
    alice = api.user("alice")
    node = api.server(alice)
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=2, frames_per_task=2)
    api.schedule()
    attempt_id = _beat(api, node, metrics=SAMPLE)["assignments"][0]["attempt_id"]
    api.event(node, attempt_id, status="RUNNING", progress=0.5)
    _beat(api, node, running=[attempt_id], metrics=SAMPLE)

    for shown in (_listed(api, alice, node), api.client.get(f"/servers/{node['id']}", headers=alice).json()):
        assert shown["last_metrics"]["gpus"][0]["memory_used"] == 1475
        [workload] = shown["active_workloads"]
        assert (workload["attempt_id"], workload["job_id"], workload["status"]) == (attempt_id, job["id"], "RUNNING")
        assert workload["workload_type"] == "blender-render" and workload["progress"] == 0.5

    api.event(node, attempt_id, status="SUCCEEDED")
    assert _listed(api, alice, node)["active_workloads"] == []


def test_host_telemetry_falls_back_to_the_heartbeat_gpu_sample(api):
    alice = api.user("alice")
    node = api.server(alice)
    _beat(api, node, metrics=SAMPLE)
    summary = api.client.get(f"/telemetry/v1/hosts/{node['id']}/summary", headers=alice)
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["metrics"]["cpu_percent"] == 23.7
    [gpu] = body["metrics"]["gpu"]
    assert (gpu["device_uuid"], gpu["gpu_util_pct"], gpu["memory_used_mb"], gpu["memory_total_mb"]) == (
        "GPU-x",
        37,
        1475,
        4096,
    )
    assert body["active_workloads"] == []
