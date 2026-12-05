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


