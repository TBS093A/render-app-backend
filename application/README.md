# Render App Backend Microservices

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
   - monitoring performed tasks (metrics)
 - from `Client` (REST) to `Worker Nodes` (gRPC):
   - rendering:
     - initialization

### Worker Nodes

Worker Nodes has shared volume with DB Engine Nodes where all of renders and models will be located.

Worker Nodes communication duties:
 - from `Master Nodes` (gRPC):
   - performing initialized task (from Master Nodes)
 - to `DB Engine Nodes` (gRPC):
   - stream information about progress / errors / warnings / utilization resources (metrics)
   - renders initialization (rendering with save effects on shared volume)

### DB Engine Nodes

DB Engine Nodes has shared volume with Worker Nodes.

DB Engine communication duties:
 - from `Master Nodes` (gRPC):
   - user management (CRUD)
   - models management (Save + Download + Delete)
   - renders management (Registering Tasks + Download + Delete)
 - from `Worker Nodes` (gRPC):
   - collect tasks metrics
 - to `Master Nodes` (gRPC):
   - stream tasks metrics


