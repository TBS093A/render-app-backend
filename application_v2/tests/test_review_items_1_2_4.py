"""Contract & integration tests for Review items #1, #2, and #4 (Compose tags, Retry output isolation, Verification deadline, Blender engine/order, CLI<->API)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from xgpu.cli import XgpuControlPlaneClient, run_cli
from xgpu.db import SessionLocal
from xgpu.jobs.domain import AttemptStatus, TaskStatus, Verification
from xgpu.jobs.models import Job
from xgpu.scheduling import reconciler
from xgpu.workloads.blender import RenderEngine
from xgpu.workloads.blender_render import BlenderRender, BlenderRenderParams
from xgpu.workloads.blender_synthetic import BlenderSynthetic, BlenderSyntheticParams
from xgpu.workloads.outputs import attempt_output_prefix, render_prefix


# ---------------------------------------------------------------------------
# Review #1 — Compose & .env.example default image tags are current (not 0.10.0 / 0.6.0)
# ---------------------------------------------------------------------------


def test_review_1_compose_and_env_example_default_tags_are_updated() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (repo_root / "compose.env.example").read_text(encoding="utf-8")
    assert "0.10.0" not in compose and "0.6.0" not in compose
    assert "0.10.0" not in env_example and "0.6.0" not in env_example
    assert "XGPU_BACKEND_TAG:-0.42.1" in compose
    assert "XGPU_FRONTEND_TAG:-0.13.3" in compose


# ---------------------------------------------------------------------------
# Review #2 — Per-attempt isolated storage prefix & accepted-outputs manifest
# ---------------------------------------------------------------------------


def test_review_2_late_upload_from_lost_attempt_does_not_overwrite_published_outputs(api) -> None:
    owner = api.user("retry_owner")
    srv = api.server(owner, name="gpu-1", tasks_limit=1)
    scene = api.blend_model(owner, name="retry-scene")
    job = api.render_job(owner, scene["id"], frame_start=1, frame_end=1)

    t0 = datetime.utcnow()
    api.schedule(now=t0)
    hb1 = api.heartbeat(srv)
    assert len(hb1["assignments"]) == 1
    a1 = hb1["assignments"][0]
    a1_id = a1["attempt_id"]
    a1_prefix = a1["outputs"]["prefix"]
    assert f"attempts/{a1_id}/" in a1_prefix

    # Attempt 1 starts, then loses lease before finishing
    api.event(srv, a1_id, status="RUNNING")
    api.schedule(now=t0 + timedelta(seconds=120))  # expires lease -> LOST & requeued!

    # Attempt 2 picks up the task with a DISTINCT isolated prefix
    api.heartbeat(srv)
    api.schedule(now=datetime.utcnow())
    hb2 = api.heartbeat(srv)
    assert len(hb2["assignments"]) == 1
    a2 = hb2["assignments"][0]
    a2_id = a2["attempt_id"]
    a2_prefix = a2["outputs"]["prefix"]
    assert a2_id != a1_id
    assert f"attempts/{a2_id}/" in a2_prefix
    assert a2_prefix != a1_prefix

    # Attempt 2 writes the real accepted frame and completes SUCCEEDED
    api.event(srv, a2_id, status="RUNNING")
    api.storage.put(a2_prefix + "frame_0001.png", b"GOOD_FRAME_FROM_ATTEMPT_2")
    api.event(srv, a2_id, status="SUCCEEDED")
    api.schedule(now=t0 + timedelta(seconds=130))

    # Late / stale upload from Attempt 1 arrives AFTER Attempt 2 succeeded!
    api.storage.put(a1_prefix + "frame_0001.png", b"STALE_CORRUPT_FRAME_FROM_ATTEMPT_1")

    # Published manifest & GET /jobs/{id}/outputs strictly point to Attempt 2's file!
    manifest_resp = api.client.get(f"/jobs/{job['id']}/outputs/manifest", headers=owner)
    assert manifest_resp.status_code == 200, manifest_resp.text
    manifest = manifest_resp.json()
    assert len(manifest["files"]) == 1
    assert manifest["files"][0]["attempt_id"] == a2_id
    assert manifest["files"][0]["key"] == a2_prefix + "frame_0001.png"
    assert api.storage.read(manifest["files"][0]["key"], 1024) == b"GOOD_FRAME_FROM_ATTEMPT_2"

    outputs_resp = api.client.get(f"/jobs/{job['id']}/outputs", headers=owner)
    assert outputs_resp.status_code == 200, outputs_resp.text
    items = outputs_resp.json()["items"]
    assert len(items) == 1
    assert items[0]["name"] == "frame_0001.png"
    assert f"attempts/{a2_id}/frame_0001.png" in items[0]["url"]
    assert f"attempts/{a1_id}/" not in items[0]["url"]


def test_review_2_publish_accepted_outputs_works_with_minio_storage_adapter() -> None:
    """Regression: publish_accepted_outputs must use Storage.put_bytes(), not FakeStorage-only put()."""
    from types import SimpleNamespace

    from xgpu.storage.base import MinioStorage
    from xgpu.workloads.outputs import (
        append_published_manifest_entry,
        publish_accepted_outputs,
        read_published_manifest,
    )

    assert not hasattr(MinioStorage, "put"), "MinioStorage must expose put_bytes(), not put()"

    class _StubMinioResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return self._payload

        def close(self) -> None:
            pass

        def release_conn(self) -> None:
            pass

    class _StubMinioClient:
        def __init__(self) -> None:
            self.objects: dict[tuple[str, str], bytes] = {}

        def put_object(self, bucket: str, key: str, data, length: int):
            raw = data.read(length)
            assert len(raw) == length
            self.objects[(bucket, key)] = raw
            return SimpleNamespace(etag="etag-1", version_id="v1")

        def list_objects(self, bucket: str, prefix: str = "", recursive: bool = True):
            return [
                SimpleNamespace(object_name=k, size=len(v))
                for (b, k), v in sorted(self.objects.items())
                if b == bucket and k.startswith(prefix)
            ]

        def stat_object(self, bucket: str, key: str):
            return SimpleNamespace(size=len(self.objects[(bucket, key)]))

        def get_object(self, bucket: str, key: str):
            return _StubMinioResponse(self.objects[(bucket, key)])

    stub = _StubMinioClient()
    storage = MinioStorage.__new__(MinioStorage)
    storage._client = stub
    storage._signer = stub
    storage._bucket = "xgpu"

    base_prefix = "7/renders/job-minio-1/"
    attempt_prefix = attempt_output_prefix(base_prefix, 42)
    storage.put_bytes(attempt_prefix + "frame_0001.png", b"PNGDATA")

    job = SimpleNamespace(
        id="job-minio-1",
        user_id=7,
        tasks=[
            SimpleNamespace(
                id=10,
                index=0,
                is_check=False,
                attempt_list=[SimpleNamespace(id=42, status=AttemptStatus.SUCCEEDED)],
            )
        ],
    )

    manifest = publish_accepted_outputs(storage, job, base_prefix)
    assert len(manifest["files"]) == 1
    assert manifest["files"][0]["key"] == attempt_prefix + "frame_0001.png"

    loaded = read_published_manifest(storage, job)
    assert loaded == manifest

    updated = append_published_manifest_entry(
        storage,
        job.user_id,
        job.id,
        name="video/video.mp4",
        key=base_prefix + "video/video.mp4",
        attempt_id=99,
        task_id=20,
    )
    assert updated is not None
    assert [f["name"] for f in read_published_manifest(storage, job)["files"]] == [
        "frame_0001.png",
        "video/video.mp4",
    ]


# ---------------------------------------------------------------------------
# Review #4a — Verification deadline resolves missing checker as explicit INCONCLUSIVE
# ---------------------------------------------------------------------------


def test_review_4a_verification_deadline_resolves_missing_checker_as_inconclusive(api, monkeypatch) -> None:
    monkeypatch.setenv("XGPU_VERIFY_RATE", "1.0")
    monkeypatch.setenv("XGPU_VERIFY_DEADLINE_SECONDS", "60")
    from xgpu.config import get_settings

    get_settings.cache_clear()
    try:
        host_owner = api.user("ver_host")
        job_owner = api.user("ver_user")
        srv = api.server(host_owner, name="only-one-node", shared=True, tasks_limit=1)
        scene = api.blend_model(job_owner, name="ver-scene")
        job = api.render_job(job_owner, scene["id"], frame_start=1, frame_end=1)

        t0 = datetime.utcnow()
        api.schedule(now=t0)
        hb = api.heartbeat(srv)
        a_id = hb["assignments"][0]["attempt_id"]
        a_prefix = hb["assignments"][0]["outputs"]["prefix"]
        api.event(srv, a_id, status="RUNNING")
        api.storage.put(a_prefix + "frame_0001.png", b"rendered-frame")
        api.event(srv, a_id, status="SUCCEEDED")

        # Immediately after completion, task awaits verification on a second checker node
        with SessionLocal() as db:
            j = db.get(Job, job["id"])
            work_task = next(t for t in j.tasks if not t.is_check)
            assert work_task.verification == Verification.PENDING

        # After verify_deadline_seconds (60s) with NO checker node, reconciler resolves explicitly as INCONCLUSIVE!
        api.schedule(now=t0 + timedelta(seconds=120))
        with SessionLocal() as db:
            j = db.get(Job, job["id"])
            work_task = next(t for t in j.tasks if not t.is_check)
            check_tasks = [t for t in j.tasks if t.is_check]
            assert work_task.verification == Verification.INCONCLUSIVE
            assert len(check_tasks) == 1 and check_tasks[0].status == TaskStatus.CANCELLED
            assert j.status.value == "SUCCEEDED"
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Review #4b — Blender engine selection & CLI argument ordering (-E before --python-expr)
# ---------------------------------------------------------------------------


def test_review_4b_blender_engine_selection_and_cli_argument_ordering() -> None:
    # Render: -E CYCLES precedes --python-expr and -a
    r_cmd = BlenderRender().build_command(
        BlenderRenderParams(model_id=1, engine=RenderEngine.CYCLES, resolution_x=640, samples=16, device="CUDA"),
        1,
        2,
    )
    assert r_cmd.index("-E") < r_cmd.index("--python-expr") < r_cmd.index("-a")
    assert r_cmd[r_cmd.index("-E") + 1] == "CYCLES"
    assert r_cmd[-2:] == ["--cycles-device", "CUDA"]

    # Synthetic: -E CYCLES precedes --python-expr (where bpy.ops.render.render() runs!)
    s_cmd = BlenderSynthetic().build_command(
        BlenderSyntheticParams(model_id=1, engine=RenderEngine.CYCLES, device="CPU"),
        0,
        2,
        {},
    )
    assert s_cmd.index("-E") < s_cmd.index("--python-expr")
    assert s_cmd[s_cmd.index("-E") + 1] == "CYCLES"

    # EEVEE in Blender 4.2+ emits BLENDER_EEVEE_NEXT
    e_cmd = BlenderRender().build_command(
        BlenderRenderParams(model_id=1, engine="BLENDER_EEVEE"),
        1,
        1,
    )
    assert e_cmd[e_cmd.index("-E") + 1] == "BLENDER_EEVEE_NEXT"
    assert "--cycles-device" not in e_cmd


# ---------------------------------------------------------------------------
# Review #4c — CLI <-> live FastAPI HTTP contract (Idempotency-Key, logs, cancel, export-manifest)
# ---------------------------------------------------------------------------


def test_review_4c_cli_matches_live_api_contract(api) -> None:
    headers = api.user("cli_user")
    scene = api.blend_model(headers, name="cli-scene")

    class TestClientTransport:
        def request(
            self,
            method: str,
            path: str,
            *,
            body: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            merged = {**auth_headers, **(headers or {})}
            resp = api.client.request(method, path, json=body, headers=merged)
            assert resp.status_code < 400, f"{method} {path} -> {resp.status_code}: {resp.text}"
            return resp.json()

    auth_headers = headers
    client = XgpuControlPlaneClient(TestClientTransport())

    spec_yaml = f"""
schema_version: xgpu/v1
workload_type: blender-render
idempotency_key: cli-idem-001
params:
  model_id: {scene['id']}
  frame_start: 1
  frame_end: 1
"""
    # Repeated submit with same idempotency_key deduplicates on live POST /jobs
    j1 = run_cli(["submit", spec_yaml], client)
    j2 = run_cli(["submit", spec_yaml], client)
    assert j1["id"] == j2["id"]

    # status, logs, cancel all pass live FastAPI routes
    st = run_cli(["status", j1["id"]], client)
    assert st["id"] == j1["id"]
    logs = run_cli(["logs", j1["id"]], client)
    assert logs["job_id"] == j1["id"] and isinstance(logs["attempts"], list)
    cancelled = run_cli(["cancel", j1["id"]], client)
    assert cancelled["status"] == "CANCELLED"

    # export-manifest passes live GET /experiments/v1/runs/{run_id}/manifest
    org = api.client.post("/organizations", headers=headers, json={"name": "CLI Org", "slug": "cli-org-4c"}).json()
    proj = api.client.post(
        f"/organizations/{org['id']}/projects",
        headers=headers,
        json={"name": "CLI Proj", "slug": "cli-proj-4c"},
    ).json()
    exp = api.client.post(
        "/experiments/v1/experiments",
        headers=headers,
        json={"project_id": proj["id"], "name": "cli-exp"},
    ).json()
    run_resp = api.client.post(
        f"/experiments/v1/experiments/{exp['id']}/runs",
        headers=headers,
        json={
            "name": "cli-run-1",
            "manifest": {
                "git_sha": "abc1234",
                "image_digest": "sha256:1111",
                "lockfile_digest": "sha256:2222",
                "framework": "pytorch==2.4",
                "cuda_version": "12.4",
                "driver_version": "550.54",
                "params": {"lr": 1e-4},
                "seed": 42,
            },
        },
    )
    assert run_resp.status_code == 201, run_resp.text
    run = run_resp.json()
    exported = run_cli(["export-manifest", run["id"]], client)
    assert exported["run_id"] == run["id"]
    assert exported["manifest"]["git_sha"] == "abc1234"


# ---------------------------------------------------------------------------
# Review #3 — Full path: catalog model -> LoRA -> interrupt -> checkpoint resume -> export -> /endpoints/{id}/invoke
# ---------------------------------------------------------------------------


def test_review_3_lora_interrupt_checkpoint_resume_export_and_endpoint_invoke(api, storage) -> None:
    import hashlib

    from xgpu.workloads.checkpoints import (
        CheckpointManifest,
        CheckpointShard,
        commit_generation_manifest,
        generation_prefix,
    )

    alice = api.user("e2e_lora_user")
    base_model = api.ai_model(alice, ("config.json", "model.safetensors", "tokenizer.json"), name="tiny-llm-base")
    train_data = api.dataset(
        alice,
        {
            "train.jsonl": b'{"prompt":"What is XGPU?","completion":"Distributed GPU platform."}\n',
        },
        name="lora-sft-data",
    )
    node = api.server(
        alice,
        name="gpu-e2e-1",
        capabilities=("lora-finetune", "inference-server"),
        gpu_memory_mb=0,
        tasks_limit=2,
    )

    # 1. Submit LoRA fine-tuning job (merge=True so exported AiModel is directly servable)
    job_resp = api.client.post(
        "/jobs",
        headers=alice,
        json={
            "workload_type": "lora-finetune",
            "params": {
                "ai_model_id": base_model["id"],
                "dataset_id": train_data["id"],
                "device": "CPU",
                "epochs": 2,
                "merge": True,
                "resume_from_checkpoint": True,
                "name": "tiny-llm-lora-ft",
            },
        },
    )
    assert job_resp.status_code == 201, job_resp.text
    job = job_resp.json()

    # 2. Attempt 1 starts training, commits a verified checkpoint generation, then gets interrupted (worker lost)
    api.schedule()
    (a1,) = api.heartbeat(node)["assignments"]
    a1_id = a1["attempt_id"]
    out_prefix = a1["outputs"]["prefix"]
    api.event(node, a1_id, status="RUNNING", progress=0.5)
    shard_bytes = b"ckpt-step-50"
    shard_rel = "checkpoint-50/adapter_model.safetensors"
    storage.put(generation_prefix(out_prefix, 1) + shard_rel, shard_bytes)
    commit_generation_manifest(
        storage,
        out_prefix,
        CheckpointManifest(
            generation=1,
            step=50,
            shards=(
                CheckpointShard(
                    path=shard_rel,
                    sha256=hashlib.sha256(shard_bytes).hexdigest(),
                    size_bytes=len(shard_bytes),
                ),
            ),
            metrics={"loss": 0.42},
        ),
    )
    api.event(node, a1_id, status="FAILED", error="worker preempted after checkpoint-50")

    # 3. Attempt 2 resumes from the committed checkpoint generation and exports the fine-tuned AiModel
    api.schedule()
    (a2,) = api.heartbeat(node)["assignments"]
    assert a2["attempt_id"] != a1_id
    input_paths = [item["path"] for item in a2["inputs"]]
    assert any(p.startswith("/work/in/checkpoints/") and p.endswith("adapter_model.safetensors") for p in input_paths)
    api.event(node, a2["attempt_id"], status="RUNNING", progress=1.0)
    storage.put(out_prefix + "config.json", b'{"architectures":["LlamaForCausalLM"]}')
    storage.put(out_prefix + "model.safetensors", b"MERGED_LORA_WEIGHTS")
    storage.put(out_prefix + "metrics.json", b'{"train_loss": 0.12, "steps": 100}')
    api.event(node, a2["attempt_id"], status="SUCCEEDED")

    done_job = api.job(alice, job["id"])
    assert done_job["status"] == "SUCCEEDED"
    exported_model_id = done_job["result"]["ai_model_id"]
    assert done_job["result"]["merged"] is True
    assert done_job["result"]["metrics"]["train_loss"] == pytest.approx(0.12)

    # 4. Create InferenceEndpoint pointing to the exported fine-tuned AiModel and invoke it
    ep_resp = api.client.post(
        "/endpoints",
        headers=alice,
        json={
            "name": "tiny-llm-lora-endpoint",
            "params": {"ai_model_id": exported_model_id, "task": "text-generation", "device": "CPU"},
        },
    )
    assert ep_resp.status_code == 201, ep_resp.text
    ep = ep_resp.json()

    inv = api.client.post(
        f"/endpoints/{ep['id']}/invoke",
        headers=alice,
        json={"input": {"prompt": "What is XGPU?"}, "wait_seconds": 0},
    )
    assert inv.status_code == 202, inv.text
    req_id = inv.json()["id"]

    # Scale replica up, claim request, and return fine-tuned model output
    api.schedule()  # launches replica job
    api.schedule()  # places replica attempt on worker
    (replica_asgn,) = api.heartbeat(node)["assignments"]
    replica_attempt = replica_asgn["attempt_id"]
    api.event(node, replica_attempt, status="RUNNING")
    claimed = api.client.post(
        f"/agent/v1/attempts/{replica_attempt}/requests",
        headers=node["agent"],
        json={"limit": 1, "wait_seconds": 0},
    )
    assert claimed.status_code == 200 and len(claimed.json()["requests"]) == 1
    assert claimed.json()["requests"][0]["id"] == req_id

    answered = api.client.post(
        f"/agent/v1/attempts/{replica_attempt}/responses",
        headers=node["agent"],
        json={"answers": [{"id": req_id, "output": {"text": "Distributed GPU platform."}}]},
    )
    assert answered.status_code == 200 and answered.json()["accepted"] == [req_id]

    final = api.client.get(f"/endpoints/{ep['id']}/requests/{req_id}", headers=alice).json()
    assert final["status"] == "DONE"
    assert final["output"] == {"text": "Distributed GPU platform."}

