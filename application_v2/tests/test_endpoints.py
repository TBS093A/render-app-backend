"""Inference endpoints: requests relayed to autoscaled replica jobs, scale to zero when idle."""

from datetime import datetime, timedelta

from xgpu.config import get_settings

MODEL_FILES = ("config.json", "model.safetensors")


def endpoint(api, headers, **body):
    model = api.ai_model(headers, MODEL_FILES)
    params = {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU"}
    response = api.client.post("/endpoints", json={"name": "chat", "params": params, **body}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def invoke(api, headers, endpoint_id, prompt="hi", wait=0):
    body = {"input": {"prompt": prompt}, "wait_seconds": wait}
    return api.client.post(f"/endpoints/{endpoint_id}/invoke", json=body, headers=headers)


def replica_node(api, headers, **kwargs):
    return api.server(headers, capabilities=("inference-server",), gpu_memory_mb=0, **kwargs)


def claim(api, node, attempt_id, limit=4):
    body = {"limit": limit, "wait_seconds": 0}
    response = api.client.post(f"/agent/v1/attempts/{attempt_id}/requests", json=body, headers=node["agent"])
    assert response.status_code == 200, response.text
    return response.json()


def answer(api, node, attempt_id, *answers):
    response = api.client.post(
        f"/agent/v1/attempts/{attempt_id}/responses", json={"answers": list(answers)}, headers=node["agent"]
    )
    assert response.status_code == 200, response.text
    return response.json()["accepted"]


def test_replicas_are_not_jobs_users_submit(api):
    alice = api.user("alice")
    names = [w["name"] for w in api.client.get("/workloads", headers=alice).json()]
    assert "inference-server" not in names
    model = api.ai_model(alice, MODEL_FILES)
    body = {"workload_type": "inference-server", "params": {"ai_model_id": model["id"], "task": "embeddings"}}
    response = api.client.post("/jobs", json=body, headers=alice)
    assert response.status_code == 422 and "started by the platform" in response.text


def test_endpoint_params_are_checked_by_the_replica_workload(api):
    alice, bob = api.user("alice"), api.user("bob")
    private = api.ai_model(bob, MODEL_FILES)
    body = {"name": "x", "params": {"ai_model_id": private["id"], "task": "embeddings"}}
    assert api.client.post("/endpoints", json=body, headers=alice).status_code == 403
    body["params"]["task"] = "dance"
    assert api.client.post("/endpoints", json=body, headers=bob).status_code == 422
    body = {**body, "params": {"ai_model_id": private["id"], "task": "ocr"}, "min_replicas": 3, "max_replicas": 2}
    assert api.client.post("/endpoints", json=body, headers=bob).status_code == 422


def test_a_request_starts_a_replica_that_answers_it(api):
    alice = api.user("alice")
    created = endpoint(api, alice)
    assert created["replicas"] == []  # scale to zero: nothing runs before the first request

    queued = invoke(api, alice, created["id"], prompt="Hello")
    assert queued.status_code == 202 and queued.json()["status"] == "PENDING"
    api.schedule()  # starts a replica job
    (replica_id,) = api.client.get(f"/endpoints/{created['id']}", headers=alice).json()["replicas"]
    node = replica_node(api, alice)
    api.schedule()  # places it
    (assignment,) = api.heartbeat(node)["assignments"]
    assert assignment["job_id"] == replica_id
    assert assignment["image"] == get_settings().inference_image
    assert assignment["relay"] == {"requests": "/work/in/requests", "responses": "/work/out/responses"}
    assert assignment["outputs"] == {} and assignment["command"][:2] == ["python", "-c"]

    attempt = assignment["attempt_id"]
    api.event(node, attempt, status="RUNNING")
    claimed = claim(api, node, attempt)
    assert claimed == {
        "requests": [{"id": queued.json()["id"], "input": {"prompt": "Hello"}}],
        "cancelled_request_ids": [],
        "stop": False,
    }
    assert claim(api, node, attempt)["requests"] == []  # claimed once
    assert answer(api, node, attempt, {"id": queued.json()["id"], "output": {"text": "Hi!"}}) == [queued.json()["id"]]

    done = api.client.get(f"/endpoints/{created['id']}/requests/{queued.json()['id']}", headers=alice).json()
    assert (done["status"], done["output"]) == ("DONE", {"text": "Hi!"})


def test_an_answered_request_returns_at_once(api):
    alice = api.user("alice")
    created = endpoint(api, alice, min_replicas=1)
    api.schedule()
    node = replica_node(api, alice)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    queued = invoke(api, alice, created["id"]).json()
    (request,) = claim(api, node, assignment["attempt_id"])["requests"]
    answer(api, node, assignment["attempt_id"], {"id": request["id"], "error": "CUDA out of memory"})
    failed = api.client.get(f"/endpoints/{created['id']}/requests/{queued['id']}", headers=alice).json()
    assert (failed["status"], failed["error"]) == ("FAILED", "CUDA out of memory")


def test_requests_of_a_lost_replica_go_to_the_next_one(api):
    alice = api.user("alice")
    created = endpoint(api, alice, min_replicas=1)
    api.schedule()
    node = replica_node(api, alice, tasks_limit=2)
    api.schedule()
    (first,) = api.heartbeat(node)["assignments"]
    queued = invoke(api, alice, created["id"]).json()
    claim(api, node, first["attempt_id"])
    api.event(node, first["attempt_id"], status="FAILED", error="container exited")
    api.schedule()  # the request is pending again; the task is retried
    (second,) = api.heartbeat(node)["assignments"]
    (request,) = claim(api, node, second["attempt_id"])["requests"]
    assert request["id"] == queued["id"]
    assert answer(api, node, first["attempt_id"], {"id": queued["id"], "output": "late"}) == []  # not its own anymore


def test_scaling_up_with_the_backlog_and_down_to_zero_when_idle(api):
    alice = api.user("alice")
    created = endpoint(api, alice, max_replicas=2, target_backlog=3, idle_seconds=60)
    for _ in range(5):
        invoke(api, alice, created["id"])
    api.schedule()
    assert len(api.client.get(f"/endpoints/{created['id']}", headers=alice).json()["replicas"]) == 2

    node = replica_node(api, alice, tasks_limit=2)
    api.schedule()
    for assignment in api.heartbeat(node)["assignments"]:
        for request in claim(api, node, assignment["attempt_id"])["requests"]:
            answer(api, node, assignment["attempt_id"], {"id": request["id"], "output": "ok"})
    api.schedule()  # nothing waits, but it was used a moment ago: the replicas stay
    assert len(api.client.get(f"/endpoints/{created['id']}", headers=alice).json()["replicas"]) == 2
    api.schedule(datetime.utcnow() + timedelta(seconds=61))
    assert api.client.get(f"/endpoints/{created['id']}", headers=alice).json()["replicas"] == []


def test_a_request_nobody_answers_times_out(api):
    alice = api.user("alice")
    created = endpoint(api, alice)
    queued = invoke(api, alice, created["id"]).json()
    timeout = get_settings().endpoint_request_timeout_seconds
    api.schedule(datetime.utcnow() + timedelta(seconds=timeout + 1))
    expired = api.client.get(f"/endpoints/{created['id']}/requests/{queued['id']}", headers=alice).json()
    assert (expired["status"], expired["error"]) == ("FAILED", "timed out")


def test_endpoints_are_their_owners(api):
    alice, bob = api.user("alice"), api.user("bob")
    created = endpoint(api, alice, min_replicas=1)
    assert api.client.get(f"/endpoints/{created['id']}", headers=bob).status_code in (403, 404)
    assert invoke(api, bob, created["id"]).status_code in (403, 404)
    api.schedule()
    replica = api.client.get(f"/endpoints/{created['id']}", headers=alice).json()["replicas"][0]
    assert api.client.delete(f"/endpoints/{created['id']}", headers=alice).status_code == 204
    assert api.job(alice, replica)["status"] == "CANCELLED"
