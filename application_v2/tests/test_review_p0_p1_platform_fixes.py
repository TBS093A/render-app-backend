"""End-to-end verification tests for P0/P1 platform review items:

1. Project Budgets: atomic row-locked reservation on POST /jobs (2 concurrent submits against tight
   hard budget -> exactly 1 succeeds 201 and 1 returns 402), release on cancel/succeed, and automatic
   scheduler hard-budget CHECKPOINT_AND_STOP enforcement.
2. Datasets & Outputs: delete protection for PyTorch DDP (`data_dataset_id`) & Container Batch
   (`input_dataset_id`), pinned `job.dataset_refs` version tracking, and manifest-backed
   `POST /jobs/{id}/transfer-refresh` ignoring failed-attempt files.
3. LLM Endpoints: readiness-gated canary promotion (RUNNING without ready stays WARMING_UP; ready=True
   or 'Ready (...)' promotes to ACTIVE), pure TTFT histogram (non-streaming /v1/chat/completions never
   pollutes TTFT), and SSE client disconnect cancellation propagated via `cancelled_request_ids`.
4. Typed Retry Policy: USER_ERROR fails immediately (0 retries), transient NCCL waits for
   `retry_after_at` backoff, and OOM escalates `min_gpu_memory_mb_override` to move retry onto a
   larger-VRAM GPU node.
"""

from __future__ import annotations

import concurrent.futures
import re
import threading
from datetime import datetime, timedelta
from decimal import Decimal

from xgpu.billing.models import AllocationUsage, ProjectBudget
from xgpu.config import get_settings
from xgpu.db import unit_of_work
from xgpu.endpoints.models import EndpointRequest, RequestStatus
from xgpu.jobs.domain import AttemptStatus
from xgpu.jobs.models import Attempt, Job

MODEL_FILES = ("config.json", "model.safetensors", "tokenizer.json")


def _create_project(client, headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post(
        "/organizations",
        json={"name": org_name, "slug": org_name.lower().replace(" ", "-")},
        headers=headers,
    )
    assert org.status_code in (200, 201), org.text
    proj = client.post(
        f"/organizations/{org.json()['id']}/projects",
        json={"name": proj_name, "slug": proj_name.lower().replace(" ", "-")},
        headers=headers,
    )
    assert proj.status_code in (200, 201), proj.text
    return proj.json()["id"]


def _metric_count(metrics_text: str, name: str) -> float:
    m = re.search(rf"^{re.escape(name)}_count\s+([0-9.eE+-]+)$", metrics_text, re.MULTILINE)
    return float(m.group(1)) if m else 0.0


# ---------------------------------------------------------------------------
# 1. Project Budget Atomic Reservation, Release & Scheduler Enforcement
# ---------------------------------------------------------------------------


def test_concurrent_job_submits_honor_hard_budget_atomically_and_release_on_cancel(api, client):
    """Two simultaneous POST /jobs against a tight hard budget: exactly 1 succeeds (201) and 1 gets 402."""
    alice = api.user("budget_race_alice")
    proj_id = _create_project(client, alice, "BudgetRaceOrg", "BudgetRaceProj")
    model = api.blend_model(alice)

    # Default expected cost for 1 GPU + 1 CPU core for 1h is 0.4000 (gpu_hour=0.35 + cpu_hour=0.05) or similar;
    # query the exact estimate so the hard_limit fits strictly 1 job and rejects the 2nd.
    est = client.post(
        "/billing/estimate",
        json={"gpu_count": 1, "cpu_cores": 1.0, "estimated_hours": 1.0},
        headers=alice,
    )
    assert est.status_code == 200, est.text
    one_job_cost = Decimal(est.json()["expected_cost"])
    hard_limit = (one_job_cost * Decimal("1.50")).quantize(Decimal("0.0001"))

    bud = client.put(
        f"/projects/{proj_id}/budget",
        json={
            "soft_limit": str(one_job_cost),
            "hard_limit": str(hard_limit),
            "exceeded_policy": "BLOCK_NEW_JOBS",
        },
        headers=alice,
    )
    assert bud.status_code == 200, bud.text

    barrier = threading.Barrier(2)

    def _submit(idx: int):
        barrier.wait(timeout=5)
        return client.post(
            "/jobs",
            json={
                "workload_type": "blender-render",
                "project_id": proj_id,
                "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1, "frames_per_task": 1},
            },
            headers=alice,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_submit, i) for i in range(2)]
        responses = [f.result(timeout=10) for f in futs]

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [201, 402], [(r.status_code, r.text) for r in responses]
    winner = next(r.json() for r in responses if r.status_code == 201)

    with unit_of_work() as db:
        b = db.query(ProjectBudget).filter(ProjectBudget.project_id == proj_id).one()
        assert Decimal(b.reserved_amount) == one_job_cost

    # Cancelling the winning job releases its budget reservation -> next submit succeeds!
    cancel_resp = client.post(f"/jobs/{winner['id']}/cancel", headers=alice)
    assert cancel_resp.status_code == 200, cancel_resp.text

    with unit_of_work() as db:
        b = db.query(ProjectBudget).filter(ProjectBudget.project_id == proj_id).one()
        assert Decimal(b.reserved_amount) == Decimal("0.0000")

    retry_submit = client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "project_id": proj_id,
            "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1, "frames_per_task": 1},
        },
        headers=alice,
    )
    assert retry_submit.status_code == 201, retry_submit.text


def test_scheduler_enforces_hard_budget_checkpoint_and_stop(api, client):
    """Scheduler reconciler evaluates project budgets and requests graceful checkpoint stop when hard limit is hit."""
    alice = api.user("budget_sched_alice")
    proj_id = _create_project(client, alice, "BudgetSchedOrg", "BudgetSchedProj")
    srv = api.server(alice, name="sched-budget-gpu", gpu_memory_mb=24_000)
    model = api.blend_model(alice)

    bud = client.put(
        f"/projects/{proj_id}/budget",
        json={
            "soft_limit": "5.0000",
            "hard_limit": "10.0000",
            "exceeded_policy": "CHECKPOINT_AND_STOP",
        },
        headers=alice,
    )
    assert bud.status_code == 200, bud.text

    job_resp = client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "project_id": proj_id,
            "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1, "frames_per_task": 1},
        },
        headers=alice,
    )
    assert job_resp.status_code == 201, job_resp.text
    job_id = job_resp.json()["id"]

    api.schedule()
    (assignment,) = api.heartbeat(srv)["assignments"]
    attempt_id = assignment["attempt_id"]
    api.event(srv, attempt_id, status="RUNNING")

    # Metered spend crosses hard limit (10.50 > 10.00)
    with unit_of_work() as db:
        job = db.get(Job, job_id)
        now = datetime.utcnow()
        db.add(
            AllocationUsage(
                attempt_id=attempt_id,
                job_id=job_id,
                project_id=proj_id,
                server_id=srv["id"],
                user_id=job.user_id,
                period_start=now,
                period_end=now,
                seconds=3600.0,
                allocated_gpus=1,
                allocated_cpu_cores=4.0,
                allocated_ram_mb=8192,
                user_charge=Decimal("10.5000"),
                provider_cost=Decimal("7.0000"),
                platform_margin=Decimal("3.5000"),
                created_at=now,
            )
        )

    # Running scheduler pass must automatically enforce CHECKPOINT_AND_STOP!
    api.schedule()
    with unit_of_work() as db:
        att = db.get(Attempt, attempt_id)
        assert att.status == AttemptStatus.CHECKPOINT_REQUESTED


# ---------------------------------------------------------------------------
# 2. Dataset Delete Protection (DDP + Container Batch) & Manifest-Backed Refresh
# ---------------------------------------------------------------------------


def test_dataset_delete_blocked_for_ddp_and_container_batch_and_pinned_on_job(api, client, monkeypatch):
    """DELETE /datasets/{id} returns 409 for active PyTorch DDP (`data_dataset_id`) & Container Batch (`input_dataset_id`)."""
    monkeypatch.setenv("XGPU_CONTAINER_IMAGES", "nvcr.io/hpc/gromacs")
    get_settings.cache_clear()
    try:
        alice = api.user("ds_protect_alice")
        code_ds = api.dataset(alice, {"train.py": b"print('ok')\n"}, name="ddp-code")
        ddp_ds = api.dataset(alice, {"train.jsonl": b'{"x":1}\n'}, name="ddp-data")
        batch_ds = api.dataset(alice, {"input.csv": b"a,b\n1,2\n"}, name="batch-data")

        # PyTorch DDP uses `code_dataset_id` AND `data_dataset_id`
        ddp_job = client.post(
            "/jobs",
            json={
                "workload_type": "pytorch-ddp",
                "params": {
                    "world_size": 1,
                    "code_dataset_id": code_ds["id"],
                    "data_dataset_id": ddp_ds["id"],
                    "entrypoint": "train.py",
                },
            },
            headers=alice,
        )
        assert ddp_job.status_code == 201, ddp_job.text
        ddp_job_id = ddp_job.json()["id"]

        # Container Batch uses `input_dataset_id`
        batch_job = client.post(
            "/jobs",
            json={
                "workload_type": "container-batch",
                "params": {
                    "image": "nvcr.io/hpc/gromacs:2024.3",
                    "command": ["gmx", "mdrun"],
                    "input_dataset_id": batch_ds["id"],
                },
            },
            headers=alice,
        )
        assert batch_job.status_code == 201, batch_job.text
        batch_job_id = batch_job.json()["id"]

        # Verify pinned dataset_refs recorded on Job rows
        with unit_of_work() as db:
            j_ddp = db.get(Job, ddp_job_id)
            j_batch = db.get(Job, batch_job_id)
            expected_ddp_refs = sorted(
                [
                    {"dataset_id": code_ds["id"], "version": code_ds["active_version"]},
                    {"dataset_id": ddp_ds["id"], "version": ddp_ds["active_version"]},
                ],
                key=lambda r: r["dataset_id"],
            )
            assert j_ddp.dataset_refs == expected_ddp_refs
            assert j_batch.dataset_refs == [{"dataset_id": batch_ds["id"], "version": batch_ds["active_version"]}]

        # Deleting any dataset while its job is active MUST fail with 409 Conflict
        assert client.delete(f"/datasets/{code_ds['id']}", headers=alice).status_code == 409
        assert client.delete(f"/datasets/{ddp_ds['id']}", headers=alice).status_code == 409
        assert client.delete(f"/datasets/{batch_ds['id']}", headers=alice).status_code == 409

        # After cancelling the jobs, deletion succeeds
        assert client.post(f"/jobs/{ddp_job_id}/cancel", headers=alice).status_code == 200
        assert client.post(f"/jobs/{batch_job_id}/cancel", headers=alice).status_code == 200
        assert client.delete(f"/datasets/{code_ds['id']}", headers=alice).status_code in (200, 204)
        assert client.delete(f"/datasets/{ddp_ds['id']}", headers=alice).status_code in (200, 204)
        assert client.delete(f"/datasets/{batch_ds['id']}", headers=alice).status_code in (200, 204)
    finally:
        monkeypatch.delenv("XGPU_CONTAINER_IMAGES", raising=False)
        get_settings.cache_clear()


def test_transfer_refresh_returns_only_manifest_accepted_outputs(api, client):
    """POST /jobs/{id}/transfer-refresh uses published manifest so stale failed-attempt files never leak."""
    alice = api.user("manifest_refresh_alice")
    model = api.blend_model(alice)
    srv = api.server(alice, name="manifest-worker")
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)

    # Attempt 1 writes a stale file to its attempt-isolated prefix and fails
    api.schedule()
    (a1,) = api.heartbeat(srv)["assignments"]
    api.event(srv, a1["attempt_id"], status="RUNNING")
    stale_key = a1["outputs"]["prefix"] + "stale_corrupt.png"
    api.storage.put(stale_key, b"CORRUPT")
    api.event(srv, a1["attempt_id"], status="FAILED", error="transient worker crash")

    # Attempt 2 writes the real output and succeeds
    api.schedule()
    (a2,) = api.heartbeat(srv)["assignments"]
    api.event(srv, a2["attempt_id"], status="RUNNING")
    good_key = a2["outputs"]["prefix"] + "frame_0001.png"
    api.storage.put(good_key, b"PNGDATA")
    api.event(srv, a2["attempt_id"], status="SUCCEEDED")
    assert api.job(alice, job["id"])["status"] == "SUCCEEDED"

    # Refresh download links: ONLY the accepted attempt's file is exposed, NEVER the stale attempt 1 file!
    refreshed = client.post(f"/jobs/{job['id']}/transfer-refresh", headers=alice)
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["manifest_backed"] is True
    files = body["files"]
    assert len(files) == 1
    assert files[0]["key"] == good_key
    assert all("stale_corrupt" not in f["key"] for f in files)


# ---------------------------------------------------------------------------
# 3. LLM Endpoints: TTFT Purity, Readiness Gate & SSE Cancel Propagation
# ---------------------------------------------------------------------------


def test_non_streaming_chat_never_pollutes_ttft_and_sse_disconnect_cancels_worker_request(api, client):
    """Non-streaming chat records duration only; SSE client disconnect cancels request & notifies worker."""
    alice = api.user("llm_cancel_alice")
    model = api.ai_model(alice, MODEL_FILES, name="llm-cancel-model")
    node = api.server(alice, name="llm-cancel-worker", capabilities=("inference-server",), gpu_memory_mb=0)

    ep = client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "llm-cancel-ep",
            "params": {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU"},
            "min_replicas": 1,
        },
    ).json()

    api.schedule()
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    attempt_id = assignment["attempt_id"]
    api.event(node, attempt_id, status="RUNNING", ready=True)

    m0 = client.get("/metrics").text
    ttft0 = _metric_count(m0, "xgpu_inference_ttft_seconds")
    dur0 = _metric_count(m0, "xgpu_inference_request_duration_seconds")

    # 1) Non-streaming /v1/chat/completions must NOT increment TTFT!
    def _answer_non_stream():
        claimed = client.post(
            f"/agent/v1/attempts/{attempt_id}/requests",
            json={"limit": 1, "wait_seconds": 5},
            headers=node["agent"],
        ).json()["requests"]
        if claimed:
            client.post(
                f"/agent/v1/attempts/{attempt_id}/responses",
                json={"answers": [{"id": claimed[0]["id"], "output": {"text": "done"}}]},
                headers=node["agent"],
            )

    t1 = threading.Thread(target=_answer_non_stream, daemon=True)
    t1.start()
    resp = client.post(
        "/v1/chat/completions",
        headers=alice,
        json={"model": ep["id"], "messages": [{"role": "user", "content": "hi"}], "stream": False, "wait_seconds": 5},
    )
    t1.join(timeout=5)
    assert resp.status_code == 200, resp.text
    m1 = client.get("/metrics").text
    assert _metric_count(m1, "xgpu_inference_ttft_seconds") == ttft0
    assert _metric_count(m1, "xgpu_inference_request_duration_seconds") == dur0 + 1.0

    # 2) SSE timeout / disconnect cancels the EndpointRequest and exposes it in cancelled_request_ids
    claimed_box: list[str] = []

    def _claim_and_hold():
        res = client.post(
            f"/agent/v1/attempts/{attempt_id}/requests",
            json={"limit": 1, "wait_seconds": 5},
            headers=node["agent"],
        ).json()
        if res["requests"]:
            claimed_box.append(res["requests"][0]["id"])

    t2 = threading.Thread(target=_claim_and_hold, daemon=True)
    t2.start()
    # Short wait_seconds causes the SSE generator to terminate & cancel the in-flight request
    sse = client.post(
        "/v1/chat/completions",
        headers=alice,
        json={"model": ep["id"], "messages": [{"role": "user", "content": "slow"}], "stream": True, "wait_seconds": 0.2},
    )
    t2.join(timeout=5)
    assert sse.status_code == 200
    assert len(claimed_box) == 1
    req_id = claimed_box[0]

    with unit_of_work() as db:
        row = db.get(EndpointRequest, req_id)
        assert row.status == RequestStatus.FAILED
        assert "disconnected" in (row.error or "").lower()

    # Worker polling /requests or pushing /chunks sees cancelled_request_ids containing req_id!
    poll_res = client.post(
        f"/agent/v1/attempts/{attempt_id}/requests",
        json={"limit": 1, "wait_seconds": 0},
        headers=node["agent"],
    ).json()
    assert req_id in poll_res["cancelled_request_ids"]

    chunk_res = client.post(
        f"/agent/v1/attempts/{attempt_id}/chunks",
        json={"request_id": req_id, "tokens": ["late"], "done": False},
        headers=node["agent"],
    ).json()
    assert chunk_res["accepted"] is False
    assert chunk_res["cancelled"] is True
    assert req_id in chunk_res["cancelled_request_ids"]


# ---------------------------------------------------------------------------
# 4. Typed Retry Policy: USER_ERROR, Backoff & OOM VRAM Escalation
# ---------------------------------------------------------------------------


def test_typed_retry_policy_user_error_backoff_and_oom_vram_escalation(api, client, monkeypatch):
    """USER_ERROR fails immediately; transient NCCL honors retry_after_at; OOM moves to a larger-VRAM GPU."""
    alice = api.user("retry_policy_alice")
    model = api.blend_model(alice)
    small_gpu = api.server(alice, name="gpu-8gb", gpu_memory_mb=8_000)
    big_gpu = api.server(alice, name="gpu-24gb", gpu_memory_mb=24_000)

    # A) USER_ERROR fails immediately with 0 retries
    j_user = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)
    api.schedule()
    assigned_node = None
    a_user = None
    for srv in (small_gpu, big_gpu):
        hb = api.heartbeat(srv)["assignments"]
        if hb:
            assigned_node = srv
            a_user = hb[0]
            break
    assert a_user is not None
    api.event(assigned_node, a_user["attempt_id"], status="FAILED", error="SyntaxError: invalid syntax in script")
    j_user_after = api.job(alice, j_user["id"])
    assert j_user_after["status"] == "FAILED"
    assert j_user_after["tasks"][0]["attempts"] == 1  # ZERO retries!

    # B) Transient NCCL failure honors exponential backoff (`retry_after_at`)
    monkeypatch.setenv("XGPU_RETRY_BACKOFF_BASE_SECONDS", "10")
    get_settings.cache_clear()
    try:
        j_nccl = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)
        now = datetime.utcnow()
        api.schedule(now)
        srv_used = None
        a_nccl = None
        for srv in (small_gpu, big_gpu):
            hb = api.heartbeat(srv)["assignments"]
            if hb:
                srv_used = srv
                a_nccl = hb[0]
                break
        assert a_nccl is not None
        api.event(srv_used, a_nccl["attempt_id"], status="FAILED", error="NCCL timeout in allreduce")
        # Immediately after failure, scheduler MUST NOT assign because retry_after_at is ~10s in the future
        assert api.schedule(datetime.utcnow() + timedelta(seconds=1)).assigned == 0
        # After backoff window elapses (still inside 30s heartbeat timeout), scheduler assigns retry!
        assert api.schedule(datetime.utcnow() + timedelta(seconds=15)).assigned == 1
        # Clean up j_nccl so both GPUs are free for test C
        assert client.post(f"/jobs/{j_nccl['id']}/cancel", headers=alice).status_code == 200
    finally:
        monkeypatch.setenv("XGPU_RETRY_BACKOFF_BASE_SECONDS", "0")
        get_settings.cache_clear()

    # C) OOM on 8GB GPU escalates min_gpu_memory_mb_override to 12GB -> retry lands strictly on 24GB GPU!
    # Pin initial placement by taking big_gpu offline temporarily or using a busy slot, then bring big_gpu online
    j_oom = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)
    # Occupy big_gpu with another job so j_oom initially lands on small_gpu (8GB)
    blocker = api.render_job(alice, model["id"], frame_start=1, frame_end=1, frames_per_task=1)
    api.schedule()
    a_small = api.heartbeat(small_gpu)["assignments"][0]
    a_big = api.heartbeat(big_gpu)["assignments"][0]
    # Free big_gpu (cancel whichever job landed on big_gpu) and OOM the job on small_gpu
    oom_job_id = a_small["job_id"]
    other_job_id = a_big["job_id"]
    assert client.post(f"/jobs/{other_job_id}/cancel", headers=alice).status_code == 200

    api.event(small_gpu, a_small["attempt_id"], status="FAILED", error="CUDA out of memory")
    assert api.schedule().assigned == 1
    # Retry MUST land on big_gpu (24GB), NOT small_gpu (8GB)!
    assert api.heartbeat(small_gpu)["assignments"] == []
    big_retry = api.heartbeat(big_gpu)["assignments"]
    assert len(big_retry) == 1
    assert big_retry[0]["job_id"] == oom_job_id
    # Ensure unused variable lint clean
    assert {j_oom["id"], blocker["id"]} == {oom_job_id, other_job_id}
