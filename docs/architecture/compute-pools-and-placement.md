# Compute Pools, Placement Selectors & Pending Explanations (S03 + S04)

## Overview

XGPU separates **logical compute pools & declarative placement policies** (`S03`) from legacy
`ACLGroup` sharing and exposes **structured placement decisions** (`S04`) through one shared
pure-domain evaluation engine (`xgpu.scheduling.placement.evaluate_placement`).

## Key Components

| Layer | Module | Responsibility |
|-------|--------|----------------|
| Pure Domain | `xgpu/scheduling/selectors.py` | `ComputePool` enums, `Taint`, `Toleration`, `PlacementConstraints`, `PendingReason`, `PlacementDecision` |
| Policy Engine | `xgpu/scheduling/placement.py` | `diagnose_candidate`, `evaluate_placement`, `score`, `place_group` |
| Backend Adapters | `xgpu/scheduling/adapters.py` | `PlacementBackendAdapter` port (`AgentPoolPlacementAdapter`, `KubernetesPlacementAdapter`) |
| Persistence | `xgpu/compute/models.py`, `xgpu/jobs/models.py`, `migrations/versions/0013_*.py` | `compute_pools`, `compute_pool_access`, `servers.{pool_id,region,taints}`, `jobs.placement`, `task_groups.{pending_reason,pending_detail,pending_histogram,last_schedule_attempt_at}` |
| Reconciler | `xgpu/scheduling/reconciler.py` | Enforces pool access, selectors & taints; persists `PendingReason` and emits `group.pending_reason_changed` outbox events on transitions |
| Dry-Run / Explain | `xgpu/scheduling/planner.py`, `xgpu/jobs/api.py`, `xgpu/compute/pools_api.py` | `POST /pools`, `POST /pools/{id}/access`, `POST /jobs/placement-plan`, `GET /jobs/{id}/placement` |

## Invariants

1. **No silent pool cross-over**: A job requesting `placement.pool = "training"` will never land on another pool unless `placement.fallback_pools` explicitly declares an ordered fallback list.
2. **Independent pool access**: A `RESTRICTED` pool requires an explicit `ComputePoolAccess` rule (user or role) independent of `ACLGroup` membership.
3. **DRY scheduler/API parity**: `POST /jobs/placement-plan` and `GET /jobs/{id}/placement` invoke the exact same `load_candidates` + `evaluate_placement` pipeline as `assign_pending`.
4. **Structured `PendingReason`**: Distinguishes `NO_CAPACITY`, `GPU_COUNT`, `QUOTA`, `CREDITS`, `NO_COMPATIBLE_SITE`, `POLICY`, and `CAPABILITY`, paired with an `unmet_requirements` histogram.
