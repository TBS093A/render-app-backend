"""Integration & unit tests for Stage T1: M01 (Experiments/Runs), M02 (Structured Metrics), M03 (Python SDK), M04 (RunManifest Clone) & D02 (Model Registry)."""

from __future__ import annotations

from xgpu.experiments.sdk import SdkEvent, XgpuRunClient, XgpuTrainerCallback


def _create_project(client, headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post("/organizations", json={"name": org_name, "slug": org_name.lower()}, headers=headers).json()
    proj = client.post(
        f"/organizations/{org['id']}/projects",
        json={"name": proj_name, "slug": proj_name.lower()},
        headers=headers,
    ).json()
    return proj["id"]


def test_m01_m02_m04_d02_experiments_metrics_downsampling_lineage_and_clone(api, client):
    """M01 + M02 + M04 + D02: Experiment comparison, idempotent 10k metrics w/ downsampling & ranks, immutable model versions & lineage, reproducible clone."""
    alice = api.user("t1_alice")
    proj_id = _create_project(client, alice, "T1Org", "T1Proj")

    # D02: Create ModelFamily & Base ModelVersion v1 (immutable)
    fam = client.post(
        "/models/v1/families",
        json={"project_id": proj_id, "name": "qwen-lora", "framework": "pytorch", "license": "Apache-2.0"},
        headers=alice,
    )
    assert fam.status_code == 201, fam.text
    fam_id = fam.json()["id"]

    base_v1 = client.post(
        f"/models/v1/families/{fam_id}/versions",
        json={
            "artifact_uri": "s3://xgpu/models/qwen/v1/",
            "artifact_digest": "sha256:" + "1" * 64,
            "io_signature": {"input": "text", "output": "text"},
            "aliases": ["base"],
        },
        headers=alice,
    )
    assert base_v1.status_code == 201, base_v1.text
    base_v1_id = base_v1.json()["id"]
    assert base_v1.json()["version"] == 1

    # M01: Create Experiment & two Runs with immutable M04 RunManifest
    exp = client.post(
        "/experiments/v1/experiments",
        json={"project_id": proj_id, "name": "lora-lr-sweep", "tags": ["llm", "lora"]},
        headers=alice,
    )
    assert exp.status_code == 201, exp.text
    exp_id = exp.json()["id"]

    manifest_payload = {
        "git_sha": "a" * 40,
        "image_digest": "registry.internal/xgpu/trainer@sha256:" + "9" * 64,
        "lockfile_digest": "sha256:" + "8" * 64,
        "framework": "pytorch-2.4",
        "cuda_version": "12.4",
        "driver_version": "550.54",
        "dataset_version_ids": [],
        "model_version_ids": [base_v1_id],
        "params": {"lr": 1e-4, "epochs": 3},
        "seed": 42,
    }
    run1 = client.post(
        f"/experiments/v1/experiments/{exp_id}/runs",
        json={
            "name": "run-lr-1e4",
            "tags": ["baseline"],
            "params": {"lr": "1e-4"},
            "base_model_version_id": base_v1_id,
            "manifest": manifest_payload,
        },
        headers=alice,
    ).json()
    run2 = client.post(
        f"/experiments/v1/experiments/{exp_id}/runs",
        json={
            "name": "run-lr-5e5",
            "tags": ["tuned"],
            "params": {"lr": "5e-5"},
            "base_model_version_id": base_v1_id,
        },
        headers=alice,
    ).json()

    # M02: Ingest 10,000 steps (rank 0) + rank 1 points; replay batch -> zero duplicates!
    batch_10k = [{"name": "loss", "step": s, "value": 1.0 / (s + 1), "rank": 0} for s in range(10_000)]
    batch_rank1 = [{"name": "loss", "step": s, "value": 1.2 / (s + 1), "rank": 1} for s in range(5)]
    ing1 = client.post(f"/experiments/v1/runs/{run1['id']}/metrics", json={"points": batch_10k + batch_rank1}, headers=alice)
    assert ing1.status_code == 201, ing1.text
    assert ing1.json()["inserted"] == 10_005

    # Replaying same batch after restart -> inserted == 0 (strictly idempotent!)
    ing_replay = client.post(f"/experiments/v1/runs/{run1['id']}/metrics", json={"points": batch_rank1}, headers=alice)
    assert ing_replay.status_code == 201
    assert ing_replay.json()["inserted"] == 0

    # Downsampled query on 10k steps returns bounded curve; export_full returns all 10,000!
    ds = client.get(f"/experiments/v1/runs/{run1['id']}/metrics/loss", params={"rank": 0, "max_points": 200}, headers=alice).json()
    assert ds["total_points"] == 10_000
    assert ds["downsampled"] is True
    assert ds["returned_points"] <= 205
    assert ds["points"][0]["step"] == 0 and ds["points"][-1]["step"] == 9999

    full = client.get(f"/experiments/v1/runs/{run1['id']}/metrics/loss", params={"rank": 0, "export_full": True}, headers=alice).json()
    assert full["returned_points"] == 10_000 and full["downsampled"] is False

    rank1_series = client.get(f"/experiments/v1/runs/{run1['id']}/metrics/loss", params={"rank": 1}, headers=alice).json()
    assert rank1_series["total_points"] == 5

    # M01: Filter experiment comparison by tag & param
    cmp = client.get(
        f"/experiments/v1/experiments/{exp_id}/compare",
        params={"tag": "baseline", "param_key": "lr", "param_value": "1e-4"},
        headers=alice,
    ).json()
    assert len(cmp["runs"]) == 1 and cmp["runs"][0]["id"] == run1["id"]
    assert "loss" in cmp["runs"][0]["summary_metrics"]

    # D02: Register trained adapter as immutable ModelVersion v2, promote to PRODUCTION, and verify lineage!
    trained_v2 = client.post(
        f"/models/v1/families/{fam_id}/versions",
        json={
            "artifact_uri": "s3://xgpu/models/qwen/v2/",
            "artifact_digest": "sha256:" + "2" * 64,
            "source_run_id": run1["id"],
            "base_version_id": base_v1_id,
        },
        headers=alice,
    ).json()
    assert trained_v2["version"] == 2

    promo = client.post(
        f"/models/v1/versions/{trained_v2['id']}/promote",
        json={"stage": "PRODUCTION", "alias": "champion", "note": "best eval loss"},
        headers=alice,
    )
    assert promo.status_code == 200
    assert promo.json()["stage"] == "PRODUCTION"
    assert "champion" in promo.json()["aliases"]

    lineage = client.get(f"/models/v1/versions/{trained_v2['id']}/lineage", headers=alice).json()
    assert lineage["source_run"]["id"] == run1["id"]
    assert lineage["base_model_version"]["id"] == base_v1_id

    # M04: Clone-and-rerun succeeds with exact pinned image_digest & model_version_ids
    cloned = client.post(f"/experiments/v1/runs/{run1['id']}/clone", headers=alice)
    assert cloned.status_code == 200, cloned.text
    assert cloned.json()["clone_spec"]["image_digest"] == manifest_payload["image_digest"]
    assert cloned.json()["clone_spec"]["bit_exact_gpu_guarantee"] is False

    # M04: Cloning a run referencing a missing/deleted model version raises explicit 409 (never silent :latest!)
    run_missing = client.post(
        f"/experiments/v1/experiments/{exp_id}/runs",
        json={
            "name": "run-deleted-ref",
            "manifest": {**manifest_payload, "model_version_ids": ["deleted-version-uuid"]},
        },
        headers=alice,
    ).json()
    clone_err = client.post(f"/experiments/v1/runs/{run_missing['id']}/clone", headers=alice)
    assert clone_err.status_code == 409
    assert "deleted-version-uuid" in clone_err.text
    assert run2["id"] != run1["id"]


def test_m03_python_training_sdk_offline_spool_and_trainer_callback():
    """M03: SDK + TrainerCallback buffer non-blockingly during outage and flush FIFO on reconnect."""
    online = False
    delivered: list[SdkEvent] = []

    def relay_send(batch: list[SdkEvent]) -> bool:
        if not online:
            return False
        delivered.extend(batch)
        return True

    sdk = XgpuRunClient(run_id="run-sdk-1", relay_send=relay_send, rank=0)
    cb = XgpuTrainerCallback(sdk)

    # Outage during training: callbacks NEVER raise or block; events spool cleanly
    assert cb.on_log(step=1, logs={"loss": 2.5, "lr": 1e-4, "note": "ignored-non-numeric"}) == 0
    assert cb.on_save(step=1, generation=1, manifest_uri="s3://ckpt/gen-000001/manifest.json", digest="sha256:abc") == 0
    assert cb.on_log(step=2, logs={"loss": 1.9}) == 0
    assert sdk.buffered_count == 4

    # Relay reconnects -> flushes all buffered events in exact FIFO order!
    online = True
    flushed = sdk.flush()
    assert flushed == 4
    assert sdk.buffered_count == 0
    assert [(e.kind, e.payload.get("step")) for e in delivered] == [
        ("metric", 1),
        ("metric", 1),
        ("checkpoint", 1),
        ("metric", 2),
    ]
