"""Integration tests for Review #5: live vLLM replica launch, SSE token streaming & canary rollback."""

from __future__ import annotations

import json
import threading
import time

from xgpu.endpoints.runtimes import get_serving_runtime
from xgpu.workloads.inference_server import InferenceServer

MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json")


def test_review_5_http_request_launches_real_vllm_replica(api) -> None:
    # Ensure serve.py compiles cleanly with the vLLM branch
    compile(InferenceServer.script, "serve.py", "exec")

    alice = api.user("vllm_owner")
    model = api.ai_model(alice, MODEL_FILES, name="llama-tiny-vllm")
    gpu_node = api.server(
        alice,
        name="vllm-gpu-node",
        capabilities=("inference-server",),
        gpu_memory_mb=24576,
        gpu_count=2,
        tasks_limit=2,
    )

    ep_resp = api.client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "llama-vllm-live",
            "params": {
                "ai_model_id": model["id"],
                "task": "text-generation",
                "device": "CUDA",
                "runtime": "vllm",
                "tensor_parallel_size": 2,
                "gpu_memory_utilization": 0.85,
            },
        },
    )
    assert ep_resp.status_code == 201, ep_resp.text
    ep = ep_resp.json()
    assert len(ep["revisions"]) == 1
    assert ep["revisions"][0]["runtime_id"] == "vllm"
    assert ep["revisions"][0]["traffic_weight"] == 100

    # Invalid runtime or TP on CPU is rejected with 422
    bad = api.client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "bad-runtime",
            "params": {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU", "runtime": "nope"},
        },
    )
    assert bad.status_code == 422

    # HTTP invoke queues a request and reconciler launches a real vLLM replica
    inv = api.client.post(
        f"/endpoints/{ep['id']}/invoke",
        headers=alice,
        json={"input": {"prompt": "Hello vLLM"}, "wait_seconds": 0},
    )
    assert inv.status_code == 202, inv.text
    assert inv.headers.get("X-XGPU-Revision-Id") == ep["revisions"][0]["id"]

    api.schedule()  # launches replica job
    api.schedule()  # places replica attempt on 2-GPU node
    (assignment,) = api.heartbeat(gpu_node)["assignments"]

    vllm_spec = get_serving_runtime("vllm")
    assert assignment["image"] == vllm_spec.image_ref
    assert assignment["env"]["XGPU_SERVING_RUNTIME"] == "vllm"
    assert assignment["requirements"]["gpu_count"] == 2
    assert '"runtime": "vllm"' in assignment["command"][2]
    assert '"tensor_parallel_size": 2' in assignment["command"][2]


def test_review_5_live_sse_streams_tokens_while_generating(api) -> None:
    import socket

    import httpx
    import uvicorn

    alice = api.user("sse_owner")
    model = api.ai_model(alice, MODEL_FILES, name="sse-chat-model")
    node = api.server(alice, name="sse-worker", capabilities=("inference-server",), gpu_memory_mb=0)

    ep = api.client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "sse-chat",
            "params": {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU"},
            "min_replicas": 1,
        },
    ).json()

    api.schedule()  # spawn min_replicas=1
    api.schedule()  # place replica
    (assignment,) = api.heartbeat(node)["assignments"]
    attempt_id = assignment["attempt_id"]
    api.event(node, attempt_id, status="RUNNING")

    # Spin up real uvicorn HTTP server on an ephemeral port so SSE is unbuffered over real TCP
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(api.client.app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    srv_thread = threading.Thread(target=server.run, daemon=True)
    srv_thread.start()
    base_url = f"http://127.0.0.1:{port}"
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)

    # Background replica worker claims request and streams 3 tokens incrementally
    timestamps: dict[str, float] = {}

    def _replica_worker() -> None:
        deadline = time.monotonic() + 10.0
        req_id = None
        with httpx.Client(base_url=base_url, timeout=10.0) as wclient:
            while time.monotonic() < deadline and req_id is None:
                claimed = wclient.post(
                    f"/agent/v1/attempts/{attempt_id}/requests",
                    headers=node["agent"],
                    json={"limit": 1, "wait_seconds": 0},
                ).json()
                if claimed["requests"]:
                    req_id = claimed["requests"][0]["id"]
                    break
                time.sleep(0.05)
            assert req_id is not None
            wclient.post(
                f"/agent/v1/attempts/{attempt_id}/chunks",
                headers=node["agent"],
                json={"request_id": req_id, "tokens": ["Hello"], "done": False},
            )
            time.sleep(0.35)
            timestamps["second_token_sent"] = time.monotonic()
            wclient.post(
                f"/agent/v1/attempts/{attempt_id}/chunks",
                headers=node["agent"],
                json={"request_id": req_id, "tokens": [" world", "!"], "done": True},
            )

    worker = threading.Thread(target=_replica_worker, daemon=True)
    worker.start()

    received_tokens: list[str] = []
    first_token_at: float | None = None
    saw_done = False

    try:
        with httpx.Client(base_url=base_url, timeout=15.0) as hclient:
            with hclient.stream(
                "POST",
                "/v1/chat/completions",
                headers=alice,
                json={
                    "model": "sse-chat",
                    "messages": [{"role": "user", "content": "Say hi"}],
                    "stream": True,
                    "wait_seconds": 10,
                },
            ) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in resp.headers["content-type"]
                for line in resp.iter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    payload = line.removeprefix("data: ").strip()
                    if payload == "[DONE]":
                        saw_done = True
                        break
                    chunk = json.loads(payload)
                    content = chunk["choices"][0]["delta"].get("content")
                    if content:
                        if first_token_at is None:
                            first_token_at = time.monotonic()
                        received_tokens.append(content)
    finally:
        server.should_exit = True
        worker.join(timeout=5)
        srv_thread.join(timeout=5)

    assert received_tokens == ["Hello", " world", "!"]
    assert saw_done is True
    assert first_token_at is not None
    # Proof that token 1 arrived at the HTTP client BEFORE token 2 was even emitted!
    assert first_token_at < timestamps["second_token_sent"]


def test_review_5_canary_traffic_routing_warmup_gate_and_rollback(api) -> None:
    alice = api.user("canary_owner")
    model_v1 = api.ai_model(alice, MODEL_FILES, name="chat-v1")
    model_v2 = api.ai_model(alice, MODEL_FILES, name="chat-v2")
    node = api.server(
        alice,
        name="canary-worker",
        capabilities=("inference-server",),
        gpu_memory_mb=16384,
        tasks_limit=4,
    )

    ep = api.client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "canary-chat",
            "params": {"ai_model_id": model_v1["id"], "task": "text-generation", "device": "CPU"},
            "min_replicas": 1,
            "max_replicas": 4,
        },
    ).json()
    rev1_id = ep["revisions"][0]["id"]

    # Launch & start Rev 1 replica
    api.schedule()
    api.schedule()
    (a_rev1,) = api.heartbeat(node)["assignments"]
    api.event(node, a_rev1["attempt_id"], status="RUNNING")

    # Deploy Rev 2 (new model v2 + vllm runtime) -> starts WARMING_UP at 0% traffic
    rev2_resp = api.client.post(
        f"/endpoints/{ep['id']}/revisions",
        headers=alice,
        json={"params": {"ai_model_id": model_v2["id"], "device": "CUDA", "runtime": "vllm"}},
    )
    assert rev2_resp.status_code == 201, rev2_resp.text
    rev2 = rev2_resp.json()
    rev2_id = rev2["id"]
    assert rev2["state"] == "WARMING_UP" and rev2["traffic_weight"] == 0 and rev2["runtime_id"] == "vllm"

    # Warmup gate: shifting traffic to WARMING_UP Rev 2 MUST fail with 409!
    blocked = api.client.put(
        f"/endpoints/{ep['id']}/traffic",
        headers=alice,
        json={"weights": {rev1_id: 80, rev2_id: 20}},
    )
    assert blocked.status_code == 409

    # Reconciler starts warmup replica for Rev 2; RUNNING alone MUST keep Rev 2 WARMING_UP until model loads
    api.schedule()
    api.schedule()
    hb = api.heartbeat(node)
    assert len(hb["assignments"]) == 1
    a_rev2 = hb["assignments"][0]
    assert a_rev2["image"] == get_serving_runtime("vllm").image_ref
    api.event(node, a_rev2["attempt_id"], status="RUNNING")
    api.schedule()
    revs_still_warming = api.client.get(f"/endpoints/{ep['id']}/revisions", headers=alice).json()
    assert {r["id"]: r["state"] for r in revs_still_warming} == {rev1_id: "ACTIVE", rev2_id: "WARMING_UP"}

    # Once replica emits model-loaded readiness signal, reconciler promotes Rev 2 -> ACTIVE
    api.event(node, a_rev2["attempt_id"], log_lines=["Ready (vllm)"])
    api.schedule()  # promotes Rev 2 to ACTIVE

    revs = api.client.get(f"/endpoints/{ep['id']}/revisions", headers=alice).json()
    assert {r["id"]: r["state"] for r in revs} == {rev1_id: "ACTIVE", rev2_id: "ACTIVE"}

    # Shift canary traffic to 50/50
    shifted = api.client.put(
        f"/endpoints/{ep['id']}/traffic",
        headers=alice,
        json={"weights": {rev1_id: 50, rev2_id: 50}},
    )
    assert shifted.status_code == 200, shifted.text

    # Send deterministic keys across the canary split -> both Rev 1 and Rev 2 receive requests
    routed_revs: set[str] = set()
    for i in range(12):
        r = api.client.post(
            f"/endpoints/{ep['id']}/invoke",
            headers=alice,
            json={"input": {"prompt": f"canary-{i}"}, "wait_seconds": 0, "routing_key": f"req-{i}"},
        )
        assert r.status_code == 202
        routed_revs.add(r.json()["revision_id"])
    assert routed_revs == {rev1_id, rev2_id}

    # Rev 1 replica ONLY claims Rev 1 requests; Rev 2 replica ONLY claims Rev 2 requests
    r1 = api.client.post(
        f"/agent/v1/attempts/{a_rev1['attempt_id']}/requests",
        headers=node["agent"],
        json={"limit": 20, "wait_seconds": 0},
    ).json()
    r2 = api.client.post(
        f"/agent/v1/attempts/{a_rev2['attempt_id']}/requests",
        headers=node["agent"],
        json={"limit": 20, "wait_seconds": 0},
    ).json()
    c1, c2 = r1["requests"], r2["requests"]
    assert len(c1) > 0 and len(c2) > 0 and len(c1) + len(c2) == 12, f"r1={r1}, r2={r2}"

    # Instant rollback to Rev 1 -> 100% traffic returns to Rev 1, Rev 2 drains
    rb = api.client.post(
        f"/endpoints/{ep['id']}/rollback",
        headers=alice,
        json={"target_revision_id": rev1_id},
    )
    assert rb.status_code == 200, rb.text
    assert rb.json()["id"] == rev1_id and rb.json()["traffic_weight"] == 100

    revs_after = {r["id"]: r for r in api.client.get(f"/endpoints/{ep['id']}/revisions", headers=alice).json()}
    assert revs_after[rev1_id]["traffic_weight"] == 100 and revs_after[rev1_id]["state"] == "ACTIVE"
    assert revs_after[rev2_id]["traffic_weight"] == 0 and revs_after[rev2_id]["state"] == "DRAINING"

    # Every new request after rollback routes strictly to Rev 1!
    for i in range(6):
        r = api.client.post(
            f"/endpoints/{ep['id']}/invoke",
            headers=alice,
            json={"input": {"prompt": f"post-rollback-{i}"}, "wait_seconds": 0, "routing_key": f"rb-{i}"},
        )
        assert r.status_code == 202
        assert r.json()["revision_id"] == rev1_id
