"""Tests for D01 (immutable DatasetVersion & ArtifactManifest), T02 (LoRA durable checkpoints & resume),
and T03 (atomic commit-manifest-last checkpoint generations across ranks)."""

from __future__ import annotations

import ast
import hashlib
import json

import pytest

from xgpu.workloads.checkpoints import (
    CheckpointManifest,
    CheckpointPolicy,
    CheckpointShard,
    commit_generation_manifest,
    generation_prefix,
    latest_committed_generation,
)
from xgpu.workloads.inputs import CHECKPOINTS, RESUME_DIR, resume_inputs
from xgpu.workloads.lora_finetune import LoraFinetune


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _script_args(assignment: dict) -> dict:
    line = assignment["command"][2].splitlines()[1]
    return json.loads(eval(line.split("json.loads(", 1)[1][:-1]))  # noqa: S307


# --- D01: Immutable DatasetVersion & ArtifactManifest ------------------------------------------


def test_d01_pre_seal_upload_policy_cannot_mutate_published_version(api, storage):
    alice = api.user("alice")
    created = api.client.post("/datasets", json={"name": "corpus"}, headers=alice).json()
    staging_prefix = created["path"]
    upload_policy = created["upload"]
    assert upload_policy is not None

    storage.put(staging_prefix + "a.txt", b"original-a")
    storage.put(staging_prefix + "b.txt", b"original-b")

    sealed = api.client.post(f"/datasets/{created['id']}/seal", headers=alice)
    assert sealed.status_code == 200, sealed.text
    sealed_body = sealed.json()
    assert sealed_body["active_version"] == 1
    assert sealed_body["upload"] is None
    assert sealed_body["manifest_sha256"]
    published_v1 = sealed_body["published_prefix"]
    assert published_v1 and not published_v1.startswith(staging_prefix)

    # Reusing the pre-seal staging prefix cannot affect published v1
    storage.put(staging_prefix + "a.txt", b"mutated-in-staging")
    storage.put(staging_prefix + "evil.txt", b"injected-in-staging")

    verify = api.client.get(f"/datasets/{created['id']}/versions/1/verify", headers=alice).json()
    assert verify["valid"] is True and verify["mismatches"] == []
    assert storage.read(published_v1 + "a.txt", 1024) == b"original-a"
    assert published_v1 + "evil.txt" not in storage.list(published_v1)


def test_d01_tampering_detected_on_verify_and_job_submission(api, storage):
    alice = api.user("alice")
    model = api.ai_model(alice, ("config.json", "model.safetensors", "tokenizer.json"))
    ds = api.dataset(alice, {"train.txt": b"clean sample"})

    # Corrupt the published object directly in object storage
    storage.put(ds["published_prefix"] + "train.txt", b"tampered payload!")

    verify = api.client.get(f"/datasets/{ds['id']}/versions/1/verify", headers=alice).json()
    assert verify["valid"] is False
    assert verify["mismatches"] == ["hash_mismatch:train.txt"]

    # Job submission must fail closed on integrity mismatch
    resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "lora-finetune",
            "params": {"ai_model_id": model["id"], "dataset_id": ds["id"]},
        },
        headers=alice,
    )
    assert resp.status_code == 422
    assert "integrity check" in resp.text


def test_d01_version_lineage_diff_and_deletion_lock_while_job_active(api, storage):
    alice = api.user("alice")
    created = api.client.post("/datasets", json={"name": "iter"}, headers=alice).json()
    staging = created["path"]
    storage.put(staging + "keep.txt", b"same")
    storage.put(staging + "edit.txt", b"v1-content")
    storage.put(staging + "drop.txt", b"to-be-removed")
    v1 = api.client.post(f"/datasets/{created['id']}/seal", headers=alice).json()
    assert v1["active_version"] == 1

    # Stage changes for v2 using staging-upload policy (disjoint from v1)
    staging_policy = api.client.post(f"/datasets/{created['id']}/staging-upload", headers=alice)
    assert staging_policy.status_code == 200
    storage.put(staging + "edit.txt", b"v2-updated")
    storage.put(staging + "new.txt", b"brand-new")
    storage.delete_prefix(staging + "drop.txt")

    v2_resp = api.client.post(f"/datasets/{created['id']}/versions", headers=alice)
    assert v2_resp.status_code == 200, v2_resp.text
    v2 = v2_resp.json()
    assert v2["version"] == 2
    assert v2["parent_version_id"] is not None
    assert v2["diff_summary"] == {
        "added": ["new.txt"],
        "modified": ["edit.txt"],
        "removed": ["drop.txt"],
    }

    versions = api.client.get(f"/datasets/{created['id']}/versions", headers=alice).json()
    assert [v["version"] for v in versions] == [2, 1]
    assert api.client.get(f"/datasets/{created['id']}/versions/1/verify", headers=alice).json()["valid"] is True
    assert api.client.get(f"/datasets/{created['id']}/versions/2/verify", headers=alice).json()["valid"] is True

    # Submit an active job referencing the dataset: deletion must be blocked with 409 Conflict
    model = api.ai_model(alice, ("config.json", "model.safetensors", "tokenizer.json"))
    job = api.client.post(
        "/jobs",
        json={
            "workload_type": "lora-finetune",
            "params": {"ai_model_id": model["id"], "dataset_id": created["id"]},
        },
        headers=alice,
    )
    assert job.status_code == 201, job.text
    blocked = api.client.delete(f"/datasets/{created['id']}", headers=alice)
    assert blocked.status_code == 409 and "active job" in blocked.text

    # Cancel the job -> deletion now succeeds and cleans up both staging and published prefixes
    cancel = api.client.post(f"/jobs/{job.json()['id']}/cancel", headers=alice)
    assert cancel.status_code == 200, cancel.text
    deleted = api.client.delete(f"/datasets/{created['id']}", headers=alice)
    assert deleted.status_code == 200, deleted.text
    assert storage.list(staging) == []
    assert storage.list(v1["published_prefix"]) == []
    assert storage.list(v2["published_prefix"]) == []


# --- T03: Atomic commit-manifest-last checkpoint generations -----------------------------------


def test_t03_interrupted_generation_is_skipped_and_latest_committed_selected(storage):
    prefix = "1/ai_models/jobs/job-t03/"

    # Commit generation 1 (complete, verified)
    g1_pref = generation_prefix(prefix, 1)
    w1 = b"gen1-weights"
    opt1 = b"gen1-optimizer"
    storage.put(g1_pref + "checkpoint-50/adapter.safetensors", w1)
    storage.put(g1_pref + "checkpoint-50/optimizer.pt", opt1)
    m1 = CheckpointManifest(
        generation=1,
        step=50,
        world_size=1,
        shards=(
            CheckpointShard(path="checkpoint-50/adapter.safetensors", sha256=_sha256(w1), size_bytes=len(w1)),
            CheckpointShard(path="checkpoint-50/optimizer.pt", sha256=_sha256(opt1), size_bytes=len(opt1)),
        ),
    )
    commit_generation_manifest(storage, prefix, m1)

    # Generation 2: interrupted mid-upload (no manifest.json)
    g2_pref = generation_prefix(prefix, 2)
    storage.put(g2_pref + "checkpoint-100/adapter.safetensors", b"partial-only")

    # Generation 3: manifest written, but one shard corrupted
    g3_pref = generation_prefix(prefix, 3)
    storage.put(g3_pref + "checkpoint-150/adapter.safetensors", b"corrupt-bytes")
    bad_manifest = CheckpointManifest(
        generation=3,
        step=150,
        world_size=1,
        shards=(
            CheckpointShard(
                path="checkpoint-150/adapter.safetensors",
                sha256=_sha256(b"expected-bytes"),
                size_bytes=14,
            ),
        ),
    )
    storage.put_bytes(g3_pref + "manifest.json", json.dumps(bad_manifest.to_dict()).encode())

    selected = latest_committed_generation(storage, prefix)
    assert selected is not None
    manifest, selected_prefix, rel_paths = selected
    assert manifest.generation == 1
    assert selected_prefix == g1_pref
    assert rel_paths == ["checkpoint-50/adapter.safetensors", "checkpoint-50/optimizer.pt"]

    # resume_inputs must serve ONLY generation 1
    downloads = resume_inputs(storage, prefix)
    assert [d["path"] for d in downloads] == [
        f"{RESUME_DIR}/checkpoint-50/adapter.safetensors",
        f"{RESUME_DIR}/checkpoint-50/optimizer.pt",
        f"{RESUME_DIR}/manifest.json",
    ]


def test_t03_multi_rank_commit_requires_all_ranks(storage):
    prefix = "1/ddp/jobs/job-ranks/"
    g1_pref = generation_prefix(prefix, 1)
    r0 = b"rank-0-shard"
    r1 = b"rank-1-shard"
    storage.put(g1_pref + "rank0.pt", r0)

    incomplete = CheckpointManifest(
        generation=1,
        step=10,
        world_size=2,
        shards=(CheckpointShard(path="rank0.pt", sha256=_sha256(r0), size_bytes=len(r0), rank=0),),
    )
    with pytest.raises(ValueError, match="missing ranks"):
        commit_generation_manifest(storage, prefix, incomplete)

    # Upload rank 1 shard and commit
    storage.put(g1_pref + "rank1.pt", r1)
    complete = CheckpointManifest(
        generation=1,
        step=10,
        world_size=2,
        shards=(
            CheckpointShard(path="rank0.pt", sha256=_sha256(r0), size_bytes=len(r0), rank=0),
            CheckpointShard(path="rank1.pt", sha256=_sha256(r1), size_bytes=len(r1), rank=1),
        ),
    )
    commit_generation_manifest(storage, prefix, complete)
    selected = latest_committed_generation(storage, prefix)
    assert selected is not None
    assert selected[0].generation == 1 and selected[2] == ["rank0.pt", "rank1.pt"]


# --- T02: LoRA durable checkpointing & resume --------------------------------------------------


def test_t02_lora_assignment_syncs_checkpoints_and_resumes_from_committed_generation(api, storage):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("lora-finetune",))
    model = api.ai_model(alice, ("config.json", "model.safetensors", "tokenizer.json"))
    ds = api.dataset(alice, {"a.txt": b"example text"})

    job_resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "lora-finetune",
            "params": {
                "ai_model_id": model["id"],
                "dataset_id": ds["id"],
                "checkpoint_every_steps": 25,
                "checkpoint_keep_last": 3,
                "checkpoint_keep_best_metric": "eval_loss",
            },
        },
        headers=alice,
    )
    assert job_resp.status_code == 201, job_resp.text
    job = job_resp.json()

    api.schedule()
    (attempt1,) = api.heartbeat(node)["assignments"]
    assert attempt1["outputs"]["sync_dirs"] == [CHECKPOINTS]
    args1 = _script_args(attempt1)
    assert args1["resume_dir"] == RESUME_DIR
    assert args1["checkpoint_policy"] == CheckpointPolicy(
        save_every_steps=25, keep_last=3, keep_best_metric="eval_loss", resume_from_latest=True
    ).to_dict()

    # Simulate attempt 1 committing gen-000001 and crashing while uploading gen-000002
    prefix = attempt1["outputs"]["prefix"]
    g1 = generation_prefix(prefix, 1)
    ckpt_bytes = b"lora-step-25"
    storage.put(g1 + "checkpoint-25/adapter_model.safetensors", ckpt_bytes)
    commit_generation_manifest(
        storage,
        prefix,
        CheckpointManifest(
            generation=1,
            step=25,
            shards=(
                CheckpointShard(
                    path="checkpoint-25/adapter_model.safetensors",
                    sha256=_sha256(ckpt_bytes),
                    size_bytes=len(ckpt_bytes),
                ),
            ),
        ),
    )
    # Partial gen-2 left behind on crash
    storage.put(generation_prefix(prefix, 2) + "checkpoint-50/partial.tmp", b"half-written")

    # Attempt 1 fails -> scheduler retries on attempt 2
    api.event(node, attempt1["attempt_id"], status="FAILED", error="preempted")
    api.schedule()
    (attempt2,) = api.heartbeat(node)["assignments"]
    resume_paths = [i["path"] for i in attempt2["inputs"] if i["path"].startswith(RESUME_DIR)]
    assert resume_paths == [
        f"{RESUME_DIR}/checkpoint-25/adapter_model.safetensors",
        f"{RESUME_DIR}/manifest.json",
    ]


def test_t02_finetune_script_helpers_commit_prune_and_verify_resume(tmp_path):
    """Execute the pure-Python checkpoint helpers embedded in finetune.py directly."""
    source = LoraFinetune.script
    assert "/tmp/xgpu-train" not in source
    assert 'save_strategy="no"' not in source

    tree = ast.parse(source)
    helper_names = {"_sha256_file", "discover_resume_checkpoint", "commit_local_generation"}
    helper_nodes = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in helper_names
    ]
    assert {n.name for n in helper_nodes} == helper_names

    ns = {"hashlib": hashlib, "json": json, "os": __import__("os"), "shutil": __import__("shutil")}
    from datetime import datetime, timezone

    ns["datetime"] = datetime
    ns["timezone"] = timezone
    mod = ast.Module(body=helper_nodes, type_ignores=[])
    exec(compile(mod, "finetune_helpers.py", "exec"), ns)  # noqa: S102

    commit_fn = ns["commit_local_generation"]
    discover_fn = ns["discover_resume_checkpoint"]

    ckpt_root = tmp_path / "out" / "checkpoints"
    ckpt_root.mkdir(parents=True)

    # Commit 3 generations with keep_last=2 -> gen-000001 pruned, gen-000002 & gen-000003 retained
    for gen, step in [(1, 10), (2, 20), (3, 30)]:
        hf_dir = tmp_path / f"hf/checkpoint-{step}"
        hf_dir.mkdir(parents=True, exist_ok=True)
        (hf_dir / "adapter.bin").write_bytes(f"weights-{step}".encode())
        commit_fn(str(ckpt_root), str(hf_dir), generation=gen, step=step, keep_last=2, metrics={"loss": 1.0 / gen})

    assert sorted(p.name for p in ckpt_root.iterdir()) == ["gen-000002", "gen-000003"]

    # discover_resume_checkpoint succeeds on clean gen-000003
    gen3_dir = ckpt_root / "gen-000003"
    ckpt_path, gen_num = discover_fn(str(gen3_dir))
    assert gen_num == 3
    assert ckpt_path == str(gen3_dir / "checkpoint-30")

    # Corrupting a shard makes discover_resume_checkpoint reject it cleanly
    (gen3_dir / "checkpoint-30" / "adapter.bin").write_bytes(b"corrupted!")
    assert discover_fn(str(gen3_dir)) == (None, 0)
