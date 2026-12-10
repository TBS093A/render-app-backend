# Observability, GPU Health, and Telemetry QueryGateway (Stage E3: O01, O02, OBS02)

## Architecture Overview

Core PostgreSQL stores **state, inventory, leases, and audit logs** — raw telemetry samples, multiline logs, and distributed traces live in dedicated telemetry storage accessed through Clean Architecture ports (`xgpu/telemetry/ports.py`):

- **`MetricsReader`** — per-device GPU telemetry history keyed by `device_uuid` and `project_id`.
- **`LogsReader`** — multiline log storage preserving Python/CUDA tracebacks intact, with secret redaction via `xgpu.secrets.masking.mask_text`.
- **`TracesReader`** — end-to-end distributed trace span correlation (`xgpu-api` → `xgpu-scheduler` → `xgpu-agent` / plugins).
- **`AlertRouter`** — structured hardware and operational alerts correlated with `DeviceLease.attempt_id`.
- **`BoundedTelemetryBuffer`** (`xgpu/telemetry/buffer.py`) — memory/item-bounded FIFO outage buffer that flushes in order on reconnect and meters drops via `xgpu_telemetry_buffer_dropped_total{stream}` (never claiming impossible `exactly-once` delivery across lossy host links).

## GPU Hardware Health & Auto-Quarantine (`O01`)

`POST /telemetry/v1/ingest/gpu-health` evaluates incoming `DeviceHealthSample` records against NVIDIA DCGM critical XID codes (`{31, 43, 45, 48, 63, 64, 74, 79, 94, 95}`), uncorrected ECC memory errors, and thermal thresholds:

1. Correlates each `device_uuid` with the active `DeviceLease.attempt_id` on that `Server`.
2. Emits `server.hardware_alert` events to the outbox and increments `xgpu_gpu_hardware_alerts_total{severity,code}`.
3. On any `CRITICAL` fault, automatically transitions the node to `NodeLifecycleState.QUARANTINED` (Stage E1 `S05`), records an immutable `server.lifecycle.auto_quarantine` audit entry, and prevents new scheduler placements onto the faulty node.
4. CPU-only hosts and missing sensors are explicitly reported as `"unsupported"` — never fabricated as `0`.

## Bounded-Cardinality SLI Metrics (`O02`)

`/metrics` exposes low-cardinality operational SLIs without `job_id`, `attempt_id`, or `task_id` labels:

| Metric | Labels | Purpose |
| --- | --- | --- |
| `xgpu_scheduler_pass_duration_seconds` | *(none)* | Reconciler pass latency histogram |
| `xgpu_queue_wait_seconds` | `workload_type` | Queue wait latency from submit to assignment |
| `xgpu_pending_groups_by_reason` | `reason` | Distinguishes capacity shortage vs policy/system blocks |
| `xgpu_attempt_retries_total` | `workload_type`, `reason` | Retry rate by bounded failure reason |
| `xgpu_inference_ttft_seconds` | *(none)* | Inference time-to-first-token (TTFT) |
| `xgpu_telemetry_buffer_dropped_total` | `stream` | Outage buffer overflow visibility |
| `xgpu_gpu_hardware_alerts_total` | `severity`, `code` | Hardware alert rate |

## Tenant-Isolated QueryGateway (`OBS02`)

All frontend and operator telemetry queries go through `/telemetry/v1/*`:

- Client-supplied tenant headers (`X-Tenant-Id`, `X-Scope-OrgID`) are **strictly ignored**.
- Authorized project scope is derived exclusively from the authenticated `Principal` and verified via `require_project_access`.
- Project A cannot query Project B's metrics, logs, traces, alerts, or host summaries.
