# xgpu roadmap

xgpu is a GPU job platform: users submit jobs, workload plugins split them into tasks, a
reconciling scheduler places tasks on nodes (own, shared or group servers), and a node agent
pulls work over a heartbeat and runs it in containers. Files move only through presigned
storage URLs.

Engineering rules for every stage: hexagonal modules (domain in the middle, adapters at the
edges), one place for each rule (state transitions in `jobs/domain.py`, permissions in
`authz/policy.py`, workload logic in its plugin), no copy-pasted logic, tests next to every
change (pytest on real PostgreSQL), migrations through Alembic only.

## Stage 0: platform core (done, `feat/platform-core`)

- Modular monolith `application_v2/xgpu`, PostgreSQL only, Alembic migrations.
- Job → TaskGroup → Task → Attempt state machines.
- Reconciliation loop: filter → score placement, leases and heartbeats, gang placement on one site.
- Pull-based agent protocol `/agent/v1`, transactional outbox + Redis Streams, job events over
  WebSocket, `/metrics`.
- Workload plugin registry with `blender-render` (frame splitting).
- Node agent `xgpu_agent` in Python (render-app-scripts, `feat/node-agent`); replaced by the Go agent in stage 7.

## Stage 1: a real render

- [x] Headless Blender image (Blender 4.2 LTS, CUDA/OptiX), set as `XGPU_BLENDER_IMAGE`.
- [x] One full job on real Docker and MinIO on the CPU (render, then video, through the UI).
- [ ] The same on a GPU node (OptiX/CUDA, NVENC).
- [x] Full attempt logs in object storage (uploaded by the agent, presigned link in the job
  details); only the tail lives in the database.

## Stage 2: develop, CI, deployment

- [x] Merge `feat/ci-workflows`, then the platform-core, node-agent, frontend and chart branches;
  pytest in CI. Releases push `ghcr.io/tbs093a/render-app-{backend,frontend}` (public).
- [x] `docker-compose.yml`: the whole control plane on one machine from the ghcr images
  (verified: render → video with the real agent through the UI). `MINIO_PUBLIC_URL` signs
  presigned URLs for the address browsers and nodes use.
- [x] Helm chart for the single backend image with PostgreSQL, Redis and MinIO; migrations at startup.
- [x] Agent installation as a systemd service, with NVIDIA Container Toolkit.
- [ ] Kubernetes: ArgoCD application in `cloud.config/kubernetes` (like trading.ai.backend),
  `HELM_CHARTS_TOKEN` for the release bump, chart on the helm-charts master.

## Stage 3: security for untrusted nodes

- Done (backend): clients get only presigned URLs (storage keys by id, never by name); user
  sessions and server tokens hashed at rest; server token shown once and rotatable
  (`POST /servers/{id}/token`); `Idempotency-Key` on `POST /jobs` (agent reports are already
  idempotent: a repeated terminal event gets `stop`); one access policy for every shared
  resource (`authz/policy.py`); password hashes no longer in admin responses; pytest in CI.
- Done (agent): container isolation on nodes (resource limits, no network by default,
  non-root user, dropped capabilities).
- Done: result verification and node reputation (`xgpu/verification`, README "Result
  verification"):
  - Results from other users' nodes are sampled: always during a node's probation, and more
    often the worse its record.
  - One random frame is re-rendered on a third owner's node and the frames are compared.
  - A rejected result runs again elsewhere. Reputation steers placement.
  - UI: node reputation, verdicts and check tasks in job details.
  - Verified with two real agents of different owners (compose).
- Next: verification for EXR (float comparison) and for other workloads (video: frame hashes or
  SSIM of a sample); a node owner sees why their node was rejected.

## Stage 4: frontend on the new API

- [x] Job form (from the workload `params_schema`), live progress over WebSocket, cancel,
  node list with one-time token and rotation, render gallery, 3D/AI models, groups
  (render-app-frontend `feat/api-v2`).
- [x] `/api` proxy in nginx (container) and `gatsby develop`; verified end to end through nginx
  against the backend image, PostgreSQL, Redis and MinIO.
- [x] Click-through of every view in headless Chromium, with a simulated agent driving a job to
  SUCCEEDED (live progress, render created).
- [x] Automated UI tests in CI: Playwright in render-app-frontend `e2e/`, run on the image under test
  with the released backend (`e2e/compose.yml`) and fake agents. Scenarios: auth, the render path
  (upload, node, live job, render), result verification (confirm, reject, reputation).
  `pre-merge` job `ui-e2e`.

## Stage 5: more workloads on the same core

- [x] `video-encode` (ffmpeg, NVENC or x264/x265 on the CPU): frames of a render → MP4 in the
  render's `video/` folder; "Encode video" on a render in the UI, player in its details.
  Verified end to end with the real agent (Blender render, then ffmpeg) and in the browser.
- [x] Shared workload plumbing in `workloads/base.py` (`WORK_IN/WORK_OUT`, `upload_outputs`,
  `frame_progress`); `resolve()` gets the storage, so inputs are frozen and checked at submission.
- [x] Pipelines (`/pipelines`): steps run one after another, each an ordinary job. The receiving
  workload declares what it takes from the previous result (`chains_from`, e.g. `video-encode`
  takes `render_id` from `blender-render`), so chains are checked at submission and bound when
  the next step starts (a reconciler step, idempotent across restarts). A failed or cancelled
  step ends the pipeline; finished steps keep their results, so nothing needs compensating.
  UI: "Then run" in the job form, the pipeline's steps in the job details.
- [x] `blender-synthetic`: synthetic training data from a .blend scene. Per image index, a random
  camera (distance relative to the framing, elevation, lens) and sun, drawn from (seed, index):
  any image can be re-rendered identically, and results are verified like renders.
  - Output: PNG images and COCO labels per chunk (2D boxes from projected mesh vertices,
    categories from a `category` property or the object name, camera pose, intrinsics, sun).
  - Shared Blender base for both Blender workloads (`workloads/blender.py`).
  - `GET /jobs/{id}/outputs`: the files of any job, with download links ("Files" in the UI).
  - Verified with real Blender (CPU) and two agents.
- [x] The items below (stage 5 done; each lists its own "Next").

Embarrassingly parallel first:
- [x] Datasets (`/datasets`): folders of input files. Sealed datasets are immutable and are the
  only ones jobs accept. They are shared like AI models, and synthetic job results become
  datasets. Workloads read them through `workloads/inputs.py`: keys are frozen at submission
  and each task downloads only the files it needs.
- [x] Synthetic data: keypoints and object placement beyond yaw (`keypoints`, `object_scatter`,
  `physics_drop`), verified in Blender 4.2 (a re-rendered dropped image is pixel-identical).
  Done:
  - segmentation masks (COCO RLE), depth and occlusion-aware boxes (`segmentation`);
  - object yaw, material tints and random backgrounds (`object_yaw_max`, `material_variation`,
    `random_background`);
  - HDRI backgrounds from a dataset (`background_dataset_id`).
- [x] Batch inference over a dataset (`batch-inference`): embeddings for RAG, Whisper
  transcription, OCR, image captioning, classification with `transformers` pipelines; the AI
  model is a Hugging Face snapshot from the catalog, the results a dataset. Next: text
  classification and LLM prompts over a dataset (vLLM), faster embeddings (sentence-transformers
  pooling from the model's own config).
- [x] Image generation (`image-generation`): a diffusers pipeline of the AI catalog (Stable
  Diffusion, SDXL, Flux) over a list of prompts, a seed per image (CPU noise, same latents on
  every node), the images and their prompts and seeds as a dataset; verified by regenerating one
  image per chunk. Next: video generation, image-to-image and ControlNet from a dataset of inputs.
- [x] Photogrammetry and Gaussian Splatting (`photogrammetry`): COLMAP point cloud or Poisson
  mesh, or a nerfstudio splat, as a `.ply` model of the 3D catalog. Next: textured meshes (OpenMVS),
  NeRF export, a 3D viewer in the UI.
- [x] Sweeps (`/sweeps`): one workload over a grid or a list of params, `max_parallel` trials at
  a time, the best trial by a result metric or `duration_seconds` (benchmarks). Next: random and
  Bayesian search, early stopping from live metrics.

Single GPU:
- [x] LLM fine-tuning (`lora-finetune`): LoRA/QLoRA with `peft` on a catalog model and a dataset
  of texts; the adapter or the merged model becomes an AI model, `eval_loss` the result (sweep
  objective). Next: chat templates, DPO, multi-GPU (stage 6).
- [x] On-demand inference endpoints (`/endpoints`): an AI model served by replica jobs that the
  reconciler scales with the request backlog (scale to zero when idle); the agent relays
  requests into the sandboxed container. Next: streaming tokens, vLLM for LLMs, per-endpoint
  API keys.
- [x] GPU CI runners (`ci-runner`): a GitHub Actions JIT runner for one workflow job on a node
  that allows internet access; the JIT config is kept out of the API.

Steps that leave something to undo when a later step fails (e.g. publishing) add compensation
to the pipeline saga then.

## Stage 6: distributed training

- [x] Overlay network (WireGuard/headscale) between nodes of one site, needed by NCCL: set up by the
  operator; the agent announces the node's overlay IP (`XGPU_ADDRESS`).
- [x] `pytorch-ddp` workload: node 0 hosts the rendezvous (its announced site `address`), torchrun
  `--rdzv-backend=c10d` on every node, the host network for
  multi-node gangs, checkpoints uploaded while training and handed to the restarted gang,
  `metrics.json` as the result. Elastic within an attempt: c10d rendezvous on node 0 with
  `max_restarts` (a crashed rank restarts the worker group without a new attempt);
  `XGPU_NCCL_SOCKET_IFNAME` on the agent picks the NIC of the overlay.
- [x] FSDP: `examples/pytorch-ddp` (DDP and FSDP scripts with the checkpoint/resume contract).
- [x] Scientific simulations (GROMACS, CFD, Monte Carlo): `container-batch`, a command in an
  operator-allowed image as replicas with their own seeds, checkpoints resumed on retry, the
  replicas' metrics averaged. MPI across nodes reuses the gang path when needed.
- [x] WAN training with low-communication methods: research note `docs/research/diloco.md`
  (DiLoCo rounds as task groups exchanging weights through object storage, costs, robust
  aggregation for untrusted nodes, a three-step plan to try it). Implementation is a later step.

## Stage 7: Rust and Go

- [x] Node agent rewritten in Go as a single static binary (render-app-scripts `agent/`, stdlib only;
  the protocol is one package). The Python agent is removed.
- [x] `gltf-preview` workload in Rust (wgpu): thumbnails and product renders next to Blender
  (render-app-scripts `images/gltf-preview`; renders on GPU nodes or on the CPU via lavapipe).

## Stage 8: product

- [x] GPU-hour credits (`/credits`): usage metered per attempt into a ledger, node owners earn a
  share of what others pay, admin grants, placement on other users' nodes needs a positive
  balance when `XGPU_BILLING` is on. Payments (top-ups) are not part of it.
- [x] Quotas and priorities: priority caps per role (admin override per user), a cap on a user's
  active tasks on other users' nodes.
- [x] Preemption: a node owner's jobs and higher priorities evict guests (checkpointed work resumes).
- Credits page in the UI.
