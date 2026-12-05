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
    - `random_background`: the world becomes a random colour (`background_strength_min/max`); it
      replaces the scene's world, HDRI included.
    What was drawn is recorded per image in `xgpu` (`object_yaw`, `material_tint`, `background`).
  - The category is the object's `category` property, else its name without `.001`.
  - `collection` limits labelling and framing to one collection. Each image also records the
    camera pose (camera-to-world), its intrinsics and the sun.
- **`video-encode`:** the frames of a render become an MP4 (ffmpeg, NVENC or CPU).

Every job's files: `GET /jobs/{id}/outputs[?folder=labels/]` returns a page of names with download
links ("Files" in the job details).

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


