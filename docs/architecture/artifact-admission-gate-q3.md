# Digest-Pinned Artifact Admission Control (Stage Q3: SEC07 + SEC08)

## End-to-End Flow

1. **Quarantine & Scan (`SEC07`, `xgpu-infra/xgpu_infra/quarantine.py`)**:
   - External repositories, tools/skills, MCP servers, plugins, and binaries are fetched by **40-char commit SHA** into a disposable quarantine workspace with zero access to production secrets or control-plane credentials.
   - Externally controlled rules run SAST, SCA (lockfiles), secret scanning, IaC/Dockerfile checks, and suspicious installer heuristics without executing untrusted repo CI workflows.
   - Scanner errors (`ERROR`) or incomplete coverage / missing lockfiles (`PARTIAL`) are explicit and **never** reported as `CLEAN`.

2. **Core Admission Gate (`SEC08`, `xgpu/admission/`)**:
   - Persists immutable `SourceSnapshot`, `ScanRun`, and `AdmissionDecision` records (PostgreSQL migration `0020`).
   - Every `AdmissionDecision` is strictly scoped to `(project_id, runtime_profile, artifact_digest, expires_at)` — never a global repo trust label.
   - `verify_dispatch_admission` runs at **final dispatch/start time** (both `/admission/v1/verify` and inside `xgpu/plugins/operations.py:submit_operation` for `admission_required=True` operations across REST and MCP).
   - Any post-scan change to tag (`:latest`), `artifact_digest`, `commit_sha`, `adapter_version`, `dependency_digest`, or `runtime_profile` fails closed (`403`).
   - `POST /admission/v1/advisories/revoke` matches newly published CVEs against stored SBOM components, transitions affected decisions to `REVOKED`, immediately blocks subsequent starts, and emits an explicit `drain_plan` for currently running instances.

3. **Job images at dispatch (`xgpu/admission/images.py`)**:
   - Every attempt's image is checked when the heartbeat hands it to a node, per `XGPU_IMAGE_ADMISSION`:
     `off` (default), `digest` (any image must be `@sha256`-pinned) or `enforce` (`digest`, plus images the
     user picks — `Workload.user_supplied_image`, e.g. `container-batch` — need an approved project
     `AdmissionDecision` via `verify_dispatch_admission`; personal jobs cannot use such images).
   - A denied attempt fails with `admission denied: …`, classified `VALIDATION_ERROR` (never retried).
   - Turn on `digest` only after pinning every platform image (`XGPU_BLENDER_IMAGE`, `XGPU_INFERENCE_IMAGE`, …) by digest.
