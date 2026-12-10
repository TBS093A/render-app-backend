# Graceful Preemption & Node Lifecycle State Machine (T04, S05)

## T04 — Graceful Preemption with Checkpoint Window

- **`AttemptStatus.CHECKPOINT_REQUESTED`** (`xgpu/jobs/domain.py`, migration `0018`):
  - Remains inside `ATTEMPT_ACTIVE`, keeping every `DeviceLease` fenced so no replacement or preemptor attempt can steal a GPU before the running workload finishes flushing its checkpoint or the fence expires.
  - Gang-aware: requesting graceful preemption on one rank transitions all active ranks of the same `TaskGroup` to `CHECKPOINT_REQUESTED` with a shared `checkpoint_deadline_at`.
- **Preemption Cost & Selection** (`xgpu/scheduling/preemption.py`):
  - Workloads declare `checkpoint_grace_seconds` (`LoraFinetune`: 60s, `ContainerBatch`: 60s, `PytorchDdp`: 90s; stateless workloads: 0s).
  - `Victim.checkpoint_cost` is factored into victim ranking so equal-priority stateless tasks are evicted before stateful checkpointing training jobs.
- **Agent Protocol & Hard-Stop Fallback** (`xgpu/agent/api.py`, `xgpu/scheduling/reconciler.py`):
  - `POST /agent/v1/heartbeat` delivers `checkpoint: [{attempt_id, grace_seconds, deadline_at, reason}]`.
  - Agent confirms durable checkpoint upload via `POST /agent/v1/attempts/{id}/events` with `status: "CHECKPOINT_SAVED"`, immediately releasing leases and requeuing without consuming a retry.
  - If the agent does not confirm before `checkpoint_deadline_at`, `enforce_checkpoint_deadlines` hard-stops the attempt, releases leases, and frees capacity for waiting jobs.

## S05 — Node Lifecycle State Machine

- **Separation of Concerns** (`xgpu/compute/lifecycle.py`, `xgpu/compute/models.py`):
  - Connectivity (`ServerStatus`: `ONLINE`/`OFFLINE`) is completely decoupled from schedulability (`NodeLifecycleState`: `SCHEDULABLE`, `CORDONED`, `DRAINING`, `MAINTENANCE`, `QUARANTINED`).
  - `load_candidates` restricts placements strictly to `ONLINE` + `SCHEDULABLE` nodes.
- **Operator Controls & Audit** (`xgpu/compute/api.py`):
  - `POST /servers/{id}/cordon`, `uncordon`, `drain`, `maintenance`, `quarantine`, `unquarantine`.
  - `DRAINING` checkpoints active attempts and auto-transitions to `MAINTENANCE` via `advance_drains` once zero active attempts remain.
  - `QUARANTINED` cannot be cleared by heartbeats, `PUT /agent/v1/self`, or `uncordon` (`409 Conflict`); it requires an explicit manual `POST /servers/{id}/unquarantine`.
  - Every lifecycle change emits an immutable `AuditEvent` (G05).
- **Controlled Agent Shutdown** (`POST /agent/v1/shutdown`):
  - Marks the node `DRAINING` and requests graceful checkpoints on running attempts instead of causing an immediate uncontrolled mass-restart.
