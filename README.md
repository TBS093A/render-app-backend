# Render App Backend Microservices

## Run it (docker compose)

The xgpu control plane (backend, frontend, PostgreSQL, Redis, MinIO) from the published images:

```bash
cp compose.env.example .env   # set the four secrets
docker compose up -d          # UI on http://localhost:8080
```

GPU nodes run the agent from `render-app-scripts` next to Docker, with the node token from the
UI and `http://<this host>:8080/api` as the backend. Presigned file URLs use
`XGPU_PUBLIC_STORAGE` (default `localhost:9000`): set it to an address nodes and browsers reach.
Code lives in `application_v2/` (`xgpu` package); the plan is in `ROADMAP.md`.

### Workloads

- **`blender-render`:** a frame range of a .blend scene, in chunks. The result is a render in the
  3D catalog.
- **`gltf-preview`:** turntable images of a `.glb` (or self-contained `.gltf`) model, rendered
  with wgpu: catalog thumbnails and product shots without Blender. The result is a render in the
  3D catalog (`view_0001.png` … faces the front, `result.thumbnail` is the first view).
  - `views` (1–72), `resolution_x`/`resolution_y`, `background` (`#rrggbb` or `transparent`),
    `elevation` and `fov` in degrees.
  - Renders on the CPU too (Mesa lavapipe, about a second for a small model), so `gpu` defaults
    to false; `gpu: true` keeps it on GPU nodes for heavy models and large images.
  - Image: `XGPU_GLTF_PREVIEW_IMAGE` (render-app-scripts `images/gltf-preview`). Runs in the
    sandbox without network; nodes need the `gltf-preview` capability.
- **`blender-synthetic`:** synthetic training data from a .blend scene.
  - Each image gets a random camera (distance, elevation, lens) and sun, drawn from the job seed
    and the image index: the same seed and scene give the same dataset.
  - Files: `images/img_<index>.png` and `labels/coco_<start>_<end>.json`, one COCO file per chunk
    with disjoint image ids, so merging them means concatenating `images` and `annotations`.
  - With `segmentation` (the default, Cycles only), each image also renders an object index pass
    and a depth pass. Each annotation then has:
    - its visible pixels as a COCO RLE mask;
    - the box around them (cut where other objects hide it) and the pixel `area`.
    Fully hidden objects get no annotation. `passes/img_<index>.exr` keeps R = object id and
    G = depth along the camera axis (background 1e10). Without segmentation, boxes come from
    projected mesh vertices and ignore occlusion; that box is always in `xgpu.projected_bbox`.
  - Domain randomisation (all off by default, drawn from the same seed and index):
    - `object_yaw_max`: each labelled object turns around the vertical axis through its origin.
    - `material_variation` (0–1): each labelled object's materials get their own hue, saturation and
      brightness shift. Objects sharing a material are tinted independently. Grey materials
      only change brightness.
    - `object_scatter`: each labelled object moves up to that many scene units on x and y.
    - `physics_drop`: each labelled object is lifted, tumbled at random and dropped (Blender
      rigid bodies, convex hulls) onto the scene's other visible meshes, e.g. a ground plane,
      for 100 frames before the render. The simulation restarts per image, so a re-rendered image
      (result verification) lands the same way.
    - `random_background`: the world becomes a random colour (`background_strength_min/max`); it
      replaces the scene's world, HDRI included.
    - `background_dataset_id`: a sealed dataset of HDRIs (`.hdr`, `.exr`). Each image gets one of
      them, at a random rotation and strength. The backend picks the file per image, so a task
      downloads only the HDRIs of its own images.
    What was drawn is recorded per image in `xgpu` (`object_yaw`, `object_placement`,
    `material_tint`, `background`), and each annotation has the object's final pose
    (`xgpu.object_to_world`).
  - `keypoints`: empties parented to a labelled object are its keypoints, named by their
    `keypoint` property or their name without `.001`. Each annotation gets COCO `keypoints`
    (`[x, y, v, ...]`) and `num_keypoints`, and each category its `keypoints` names. v=2 means
    visible, v=1 hidden behind something (known only with `segmentation`'s depth pass), v=0
    outside the frame or missing on that object.
  - The category is the object's `category` property, else its name without `.001`.
  - `collection` limits labelling and framing to one collection. Each image also records the
    camera pose (camera-to-world), its intrinsics and the sun.
- **`video-encode`:** the frames of a render become an MP4 (ffmpeg, NVENC or CPU).
- **`batch-inference`:** an AI model of the catalog applied to every file of a sealed dataset,
  with `transformers` pipelines in `XGPU_INFERENCE_IMAGE` (render-app-scripts `images/inference`).
  - The AI model is a Hugging Face snapshot folder (config, weights, tokenizer; upload it as a
    folder in the UI). Its files keep their names in `/work/in/model/`, so every path segment
    must be plain; hidden files such as `.cache/` are left out.
  - `task` and the files it reads: `embeddings` (text: mean-pooled, normalised vectors),
    `transcription` (audio, e.g. Whisper), `ocr` and `caption` (images, text out),
    `classification` (images, `top_k` labels).
  - Each chunk writes `results/<start>_<end>.jsonl`, one record per file (`index`, `file`, the
    result). The output is a sealed dataset of the job's owner.
  - The agent downloads the model and the files, so the container runs offline
    (`HF_HUB_OFFLINE`). `device` `CPU` needs no GPU.
  - Verification re-runs one file of a chunk on another owner's node. Results agree when
    embeddings have cosine ≥ 0.99, texts are ≥ 90 % similar, or the top label is the same.
- **`image-generation`:** text-to-image with a diffusers pipeline of the AI catalog (Stable
  Diffusion, SDXL, Flux), in the same image as `batch-inference`.
  - `prompts` (up to 100, 32 KiB together): image `n` uses prompt `n % len(prompts)`.
    `negative_prompt`, `width`/`height` (multiples of 8), `steps`, `guidance_scale`.
  - Each image's seed is drawn from the job `seed` and its index. Its noise comes from a CPU
    generator, so the same job gives the same images and any image can be generated again
    elsewhere.
  - Output: `images/img_<index>.png` and `metadata/<start>_<end>.jsonl` (index, file, prompt,
    seed), as a sealed dataset.
  - Verification regenerates one image per chunk. The tolerance is 6 % mean difference, because
    half precision drifts between GPU models.
  - The pipeline's own safety checker, if the snapshot has one, stays on.
- **`lora-finetune`:** LoRA (or QLoRA, 4-bit, CUDA) fine-tuning of a causal language model of the
  AI catalog with `transformers` + `peft`, in the same image as `batch-inference`.
  - Training texts from a sealed dataset: `.txt`/`.md` (one example per file), `.jsonl`/`.json`
    (`{"text"}` or `{"prompt", "completion"}`); `eval_fraction` of them is held out.
  - `epochs`, `learning_rate`, `batch_size`, `gradient_accumulation`, `max_length`, `lora_r`,
    `lora_alpha`, `lora_dropout`, `target_modules`, `seed`.
  - Output: a new AI model with the adapter (or with `merge` the merged model, usable on its own
    by `batch-inference`) and `metrics.json`. The job result has `metrics.eval_loss` and
    `metrics.train_loss`, so a sweep can pick the best hyperparameters.
  - Not verified by a re-run: training is as costly to repeat as to run, and not bit-exact.
- **`pytorch-ddp`:** multi-node PyTorch training (DDP, FSDP: anything `torchrun` starts) as a
  gang of `nodes` tasks that start together on one site.
  - The training code is a sealed dataset (a folder with `entrypoint`, default `train.py`), the
  - Every node runs `torchrun --nnodes --nproc_per_node --rdzv-backend=c10d --rdzv-endpoint
    --max-restarts`. The endpoint is the `address` node 0's agent announced (its site overlay IP,
    e.g. WireGuard);
    `master_addr` is the `address` rank 0's agent announced (its site overlay IP, e.g. WireGuard);
    nodes without one never join a gang. `max_restarts` restarts every rank within the attempt
    when one crashes. A multi-node gang runs on the host network instead of the
    sandbox without network; one node keeps the sandbox.
  - Checkpoints: the script writes `XGPU_CHECKPOINT_DIR`, which node 0's agent uploads while
    training runs. A lost node restarts the whole gang, and the new attempts get the uploaded
    checkpoints in `XGPU_RESUME_DIR`.
  - Output: node 0's `/work/out` (`XGPU_NODE_RANK=0`) as a sealed dataset; its `metrics.json` is the job result
    (`metrics.*`, a sweep objective). Not verified by a re-run.
  - Example DDP and FSDP scripts: `examples/pytorch-ddp/`.
- **`container-batch`:** a command in an image the operator allows (`XGPU_CONTAINER_IMAGES`, plus
  the inference image), for scientific simulations (GROMACS, OpenFOAM), Monte Carlo and
  parameter studies.
  - `tasks` independent replicas; each gets `XGPU_TASK_INDEX`, `XGPU_TASK_COUNT` and its own
    `XGPU_SEED` drawn from the job `seed`.
  - Optional input dataset in `/work/in/data` (file names kept). Each replica writes
    `tasks/<index>/` of the result dataset.
  - Checkpoints in `XGPU_CHECKPOINT_DIR` are synced while it runs, and a retried replica gets them
    back in `XGPU_RESUME_DIR` (e.g. `gmx mdrun -cpi`).
  - The job result holds the replicas' `metrics.json` averaged (`metrics.*`, `metrics.replicas`).
  - Runs in the sandbox without network; only nodes with the `container-batch` capability take it.
- **`photogrammetry`:** a sealed dataset of photos (`.jpg`, `.png`, `.tif`, at least 3) becomes a
  `.ply` model of the 3D catalog (`result.three_d_model_id`).
  - `method`: `points` (COLMAP sparse point cloud, CPU too), `mesh` (COLMAP dense reconstruction
    and Poisson mesh, CUDA) or `splat` (nerfstudio splatfacto Gaussian Splatting, CUDA,
    `splat_iterations`). `quality` is COLMAP's preset (low … extreme).
  - The COLMAP methods also write the recovered cameras (`cameras/*.txt`) next to `model.ply`.
  - Images: `XGPU_COLMAP_IMAGE` (`colmap/colmap`) and `XGPU_SPLAT_IMAGE`
    (`ghcr.io/nerfstudio-project/nerfstudio`). Runs in the sandbox; nodes need the
    `photogrammetry` capability. Blender workloads do not take `.ply` models.
- **`ci-runner`:** a GitHub Actions just-in-time runner on a GPU node, for one workflow job
  (`runs-on: [self-hosted, gpu]`, e.g. GPU tests).
  - `jit_config`: the `encoded_jit_config` of
    `gh api -X POST repos/OWNER/REPO/actions/runners/generate-jitconfig -f name=xgpu-1 -F runner_group_id=1 -f 'labels[]=gpu' --jq .encoded_jit_config`.
    It is stored apart from the params (the API shows `**********`) and sent only to the node.
  - Never retried (a JIT config registers once); `timeout_minutes` ends a runner that got no job.
  - Image `XGPU_CI_RUNNER_IMAGE` (`ghcr.io/actions/actions-runner`). It needs the internet, a
    writable root and its image's user (network mode `internet`), so only nodes with the
    `ci-runner` capability whose agent allows internet access (`XGPU_ALLOW_INTERNET`) take it.

Every job's files: `GET /jobs/{id}/outputs[?folder=labels/]` returns a page of names with download
links ("Files" in the job details).

### Datasets

A dataset is a folder of files used as job input: HDRIs, images, audio, text.
- **Create and upload:** `POST /datasets` creates an open dataset. While it is open, its owner gets
  an `upload` policy (a presigned form POST for any file under the dataset's prefix).
- **Seal:** `POST /datasets/{id}/seal` counts the files and makes the dataset immutable. Only
  sealed datasets can be job inputs, so every attempt and check task of a job sees the same files.
- **Read:** `GET /datasets/{id}/files[?folder=]` lists the files with download links.
- **Share:** datasets are shared like AI models, with `is_public` or
  `POST /groups/{id}/datasets/{dataset_id}`.
- **Job results:** `blender-synthetic`, `batch-inference` and `image-generation` jobs leave their output as a sealed
  dataset of their owner (`result.dataset_id`).

Workloads read datasets through `xgpu/workloads/inputs.py`. At submission the dataset's file keys
are frozen in the job (at most 10,000). Each task downloads only the files it needs, under names
made from their position, never from the user's file names.

### Sweeps

`POST /sweeps` runs one workload with many parameter sets (trials). Each trial is an ordinary
job, linked by `sweep_id` and `sweep_trial`.
- **Trials:** `params` is what every trial shares. Add either a `grid` (values per param; every
  combination is a trial) or explicit `trials` (overrides, one trial each), at most 100.
- **Checks:** every trial is validated when the sweep is created, so a bad value fails the
  request and no job starts.
- **Parallelism:** at most `max_parallel` trials run at once. The reconciler starts the next as
  earlier ones finish.
- **Objective:** `{"metric", "goal": "min" | "max"}`. The metric is a numeric key of the trial
  job's result (dotted when nested) or `duration_seconds` (wall time, for benchmarks).
  `result.best` is the best successful trial; `result.trials` lists every trial with its status
  and metric.
- **Outcome:** a sweep SUCCEEDED when at least one trial did. A failed trial is part of the
  answer (e.g. out of memory at that size), and a trial that could not start is recorded with
  its error. `POST /sweeps/{id}/cancel` stops the running trials and starts no more.

### Inference endpoints

`POST /endpoints` serves an AI model of the catalog on demand ("serverless GPU"). `params` are
the replica's: `ai_model_id`, `task` (`text-generation`, `embeddings`, `caption`, `ocr`,
`classification`), `device`, `min_gpu_memory_mb`. They are checked when the endpoint is created.
- **Invoke:** `POST /endpoints/{id}/invoke {"input": ..., "wait_seconds": 20}` queues a request.
  It answers 200 with the output when it is ready in time, else 202 with the request to poll at
  `GET /endpoints/{id}/requests/{request_id}`. Inputs: `{"prompt", "max_new_tokens"}`,
  `{"text"}` or `{"image_base64"}` (at most 4 MiB). A request not answered within
  `XGPU_ENDPOINT_REQUEST_TIMEOUT` (300 s) fails.
- **Replicas:** each replica is an ordinary job of the internal `inference-server` workload
  (linked by `endpoint_id`, not submittable as a job). Its one long-running task loads the
  model once and answers requests until it is cancelled. Nodes take it with the
  `inference-server` capability.
- **Relay:** the container keeps the sandbox without network. Its agent long-polls the
  endpoint's requests (`/agent/v1/attempts/{id}/requests`), writes them into
  `/work/in/requests` and sends the answers from `/work/out/responses` back. Requests of a
  replica that stops go back to the queue for the others.
- **Autoscaling** (each reconciler pass): one replica per `target_backlog` open requests,
  between `min_replicas` and `max_replicas`. After `idle_seconds` without a request it scales
  down to `min_replicas`; 0 scales to zero, and the next request then waits for a cold start.
  After a replica fails, no new one starts for a minute.
- `DELETE /endpoints/{id}` stops the replicas.

### Credits

GPU-hour credits pay for work on other users' nodes and reward the nodes' owners.
- **Metering:** each reconciler pass bills the new time of every started attempt
  (`attempts.metered_until`). Running attempts are billed in slices of at least
  `XGPU_METERING_INTERVAL` (60 s), and finished ones up to their end. Time on one's own node
  is free.
- **Prices:**
  - A GPU task gets every GPU of its node, so it pays `XGPU_CREDITS_PER_GPU_HOUR` (1.0) per
    GPU of the node.
  - A CPU task pays `XGPU_CREDITS_PER_CPU_HOUR` (0.1).
  - The node's owner earns `XGPU_PROVIDER_SHARE` (0.8) of it; the rest is the platform's.
  - `GET /credits/prices` shows the price list.
- **Ledger:** `GET /credits` returns the balance, `GET /credits/entries` the lines (`GRANT`,
  `USAGE`, `EARNING`, `ADJUSTMENT`). Lines are only ever added. Admins grant with
  `POST /admin/users/{id}/credits {"amount", "note"}`. New users get `XGPU_SIGNUP_CREDITS` (0).
- **Enforcement:** with `XGPU_BILLING=true`, a user whose balance is not positive gets no new
  work placed on other users' nodes. Their own nodes keep working for them, and running attempts
  are not stopped. With billing off (the default), usage is still metered but nothing is refused.

### Quotas and priorities

- **Priority:** jobs, sweeps and pipelines are placed by `priority` (higher first). A user may ask
  for at most `XGPU_MAX_USER_PRIORITY` (0), a `PRO_USER` for `XGPU_MAX_PRO_PRIORITY` (50), an
  admin for 100; a higher one is refused with 403.
- **Guest tasks:** `XGPU_MAX_GUEST_TASKS` caps how many tasks of one user may be active at once
  on other users' nodes (0 = no cap). Past the cap, work waits for the user's own nodes or for
  guest slots to free up.
- **Per user:** admins override both with `PUT /admin/users/{id}`
  `{"max_priority", "max_guest_tasks"}` (`null` returns to the defaults).
- **Preemption:** when a group cannot start, the scheduler may stop guests (work running on
  someone else's node) to make room: for the node's owner always, for others only when their job
  has a strictly higher priority. Work on one's own node is never stopped. The cheapest guests go
  first (lowest priority, not a gang, started last). A preempted attempt ends as `PREEMPTED`; its
  task goes back to the queue without using up a try, and workloads that keep checkpoints
  (`pytorch-ddp`, `container-batch`) resume from them. `XGPU_PREEMPTION=false` turns it off.

### Result verification

Work done on your own nodes is trusted. A task that ran on another user's (shared) node may be
checked: part of it (one random frame of a render chunk) is done again on a node of a third owner,
and the outputs are compared (frames: mean pixel difference, tolerance 2%). The job finishes only
after the verdict.

- Agreement: both nodes' reputation goes up.
- Disagreement: the result is rejected, the task runs again on a node of another owner (and is
  always checked again), and the original node's reputation goes down.
- No verdict (the check failed, outputs missing): nobody is blamed.

Reputation is `(passed + 1) / (passed + failed + 2)`. Settings:
- `XGPU_VERIFY_PROBATION`: a node's first results are all checked (default 5).
- `XGPU_VERIFY_RATE`: after that, results are checked at `max(rate, 1 - reputation)` (default 0.1).
- `XGPU_MIN_REPUTATION`: other users' nodes below this get no work (default 0.3).

Checkers need at least 0.5. OpenEXR renders are not checked yet.

## CI

The work is split into loops by what each one catches. UI tests run only where they pay off.

| Loop | When | What |
|---|---|---|
| `pre-merge` | every PR to develop (once per push), or by hand | secret scan, ruff, pytest, Semgrep, Trivy fs, image build + smoke test + Trivy image |
| `post-merge` | every merge to develop | the same gate on the merged commit, then the frontend's UI tests (`render-app-frontend` `ui-e2e.yml`) against this backend image and the latest frontend release |
| `release` | post-merge green | semver tag, master fast-forward, pushes **the image post-merge tested** (no rebuild), helm chart bump |

The frontend runs its own UI tests on PRs only with the `e2e` label, and always after a merge,
before its release. So an API change that breaks the UI stops the backend release, instead of
showing up in the next frontend PR.

## Structure

```bash

    ┌──────────────────────────────────────────────────────────────────────────────┐
    │                               db.engine.nodes                                │
    │ ┌──────────────────────┐                                                     │
    │ │                      │                                                     │
    │ │  node.db.engine.000  │  ┌──────────────────────┐                           │
    │ │                      │  │                      │                           │
    │ └──────────────────────┘  │  node.db.engine.001  │  ┌──────────────────────┐ │
    │                           │                      │  │                      │ │
    │                           └──────────────────────┘  │  node.db.engine.00X  │ │
    │                                                     │                      │ │
    │                                                     └──────────────────────┘ │
    │                                                                              │
    └────────────┬────────────────────────────────────────────────────┬────────────┘
                 │                                                    │
                 │                               renders registration │
                 │                                models registration │
                 │                                                    │
                 │                                                    │
                 │            ┌───────────────────────────────────────┴──────────────────────────────────────┐
                 │            │                                 worker.nodes                                 │
                 │            │ ┌──────────────────────┐                                                     │
                 │            │ │                      │                                                     │
                 │            │ │   node.worker.000    │  ┌──────────────────────┐                           │
 authentication  │            │ │                      │  │                      │                           │
  authorization  │            │ └──────────────────────┘  │    node.worker.001   │  ┌──────────────────────┐ │
user management  │            │                           │                      │  │                      │ │
                 │            │                           └──────────────────────┘  │    node.worker.00X   │ │
                 │            │                                                     │                      │ │
                 │            │                                                     └──────────────────────┘ │
                 │            │                                                                              │
                 │            └───────────────────────────────────────┬──────────────────────────────────────┘
                 │                                                    │
                 │                                                    │
                 │                                task initialization │
                 │                                                    │
                 │                                                    │
    ┌────────────┴────────────────────────────────────────────────────┴────────────┐
    │                                 master.nodes                                 │
    │ ┌──────────────────────┐                                                     │
    │ │                      │                                                     │
    │ │    node.master.000   │  ┌──────────────────────┐                           │
    │ │                      │  │                      │                           │
    │ └──────────────────────┘  │    node.master.001   │  ┌──────────────────────┐ │
    │                           │                      │  │                      │ │
    │                           └──────────────────────┘  │    node.master.00X   │ │
    │                                                     │                      │ │
    │                                                     └──────────────────────┘ │
    │                                                                              │
    └──────────────────────────────────────────────────────────────────────────────┘

```

table source: 
 - https://dev.to/coderallan/how-to-spice-up-your-markdown-documents-2pjg
 - https://asciiflow.com/#/

### Master Nodes

Master Nodes communication duties:
 - from `Client` (REST) to `DB Engine Nodes` (gRPC): 
   - authentication
   - authorization
   - user management (CRUD)
   - models management (Upload + Download + Deletion)
   - renders management (Download + Deletion)
 - to `Client` (WS) from `DB Engine Nodes` (gRPC):
   - stream information about utilization resources (metrics)
 - from `Client` (REST) to `Worker Nodes` (gRPC):
   - rendering tasks initialization
 - to `Client` (WS) from `Worker Nodes` (gRPC): 
   - stream information about utilization resources (metrics)
   - stream information about progress / errors / warnings of performed tasks

### Worker Nodes

Worker Nodes has shared volume with DB Engine Nodes where all of renders and models will be located.

Worker Nodes communication duties:
 - from `Master Nodes` (gRPC):
   - performing initialized task (from Master Nodes)
 - to `Master Nodes` (gRPC):
   - stream information about utilization resources (metrics) 
 - to `DB Engine Nodes` (gRPC):
   - renders initialization (rendering with save effects on shared volume)
   - stream information about progress / errors / warnings of performed tasks (for trash-renders management automatization)

### DB Engine Nodes

DB Engine Nodes has shared volume with Worker Nodes.

DB Engine communication duties:
 - from `Master Nodes` (gRPC):
   - user management (CRUD)
   - models management (Save + Download + Delete)
   - renders management (Registering Tasks + Download + Delete)
 - from `Worker Nodes` (gRPC):
   - renders initialization
   - stream information about progress / errors / warnings of performed tasks (for trash-renders management automatization)
 - to `Master Nodes` (gRPC):
   - stream information about utilization resources (metrics)
   - stream information about progress / errors / warnings of performed tasks on `Worker Nodes` (for monitoring tasks progress)


