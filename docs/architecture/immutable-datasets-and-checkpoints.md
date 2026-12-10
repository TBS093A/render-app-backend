# Immutable Dataset Versioning & Atomic Checkpoints (D01, T02, T03)

## Overview

This slice hardens XGPU's data and training durability guarantees across three Stage E1 tickets:

1. **D01 — Immutable `DatasetVersion` & `ArtifactManifest`** (`xgpu/catalog/versioning.py`, `xgpu/catalog/models.py`, migration `0017`):
   - Staging uploads write exclusively into `staging_prefix` (`{user_id}/datasets/{dataset_id}/`).
   - Sealing (`POST /datasets/{id}/seal`) or publishing a subsequent version (`POST /datasets/{id}/versions`) copies every staged object into a **disjoint** immutable version namespace (`{user_id}/published/datasets/{dataset_id}/v/{version}/`), computes per-file SHA-256 digests and an overall deterministic `manifest_sha256`, records parent lineage and `diff_summary` (`added`, `modified`, `removed`), and stores the immutable `DatasetVersion` row.
   - Because `published_prefix` is disjoint from `staging_prefix`, an S3 POST upload policy issued before `seal` can never mutate or overwrite any published version.
   - Integrity verification is available both on-demand (`GET /datasets/{id}/versions/{version}/verify`) and fail-closed during job submission (`xgpu/workloads/inputs.py:dataset_files`).
   - Deleting a dataset referenced by an active (`PENDING`/`RUNNING`) job is rejected with `409 Conflict`.

2. **T03 — Atomic Commit-Manifest-Last Checkpoint Generations** (`xgpu/workloads/checkpoints.py`, `xgpu/workloads/inputs.py`):
   - Checkpoints are written into monotonically numbered generation directories (`<output_prefix>checkpoints/gen-<NNNNNN>/...`).
   - `manifest.json` (`status = "COMMITTED"`, `generation`, `step`, `world_size`, per-shard SHA-256 digests & rank) is written **last**, only after every rank's shards are persisted and verified.
   - On resume (`resume_inputs`), `latest_committed_generation` scans generations newest-first and verifies `manifest.json`, rank coverage (`0..world_size-1`), and shard SHA-256 digests — automatically skipping any partial/interrupted or corrupted upload.

3. **T02 — Durable LoRA Fine-Tuning Checkpoints & Resume** (`xgpu/workloads/lora_finetune.py`, `xgpu/workloads/inference_scripts/finetune.py`):
   - Replaces ephemeral `/tmp/xgpu-train` + `save_strategy="no"` with durable `/work/out/checkpoints` synced continuously by the agent via `Outputs.sync_dirs = ["checkpoints"]`.
   - Exposes `CheckpointPolicy` (`checkpoint_every_steps`, `checkpoint_keep_last`, `checkpoint_keep_best_metric`, `resume_from_checkpoint`) on `LoraFinetuneParams`.
   - `CheckpointCommitCallback` wraps each Hugging Face `Trainer` checkpoint save into an atomic `gen-<NNNNNN>/manifest.json` generation, and startup automatically verifies and resumes from `/work/in/checkpoints` via `trainer.train(resume_from_checkpoint=...)`.
