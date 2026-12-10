# Readiness, Dependency Health & Degradation Policy (O03)

XGPU separates process liveness, startup bootstrap, and traffic readiness into three dedicated
HTTP probes backed by `xgpu.health.HealthPort`:

| Probe | Endpoint | Checks | HTTP 503 Behavior |
| --- | --- | --- | --- |
| **Liveness** | `GET /health/live` | Event-loop responsiveness only (no external I/O) | Never fails on DB/Redis/storage outage — prevents Kubernetes restart storms |
| **Startup** | `GET /health/startup` | Bootstrap complete (migrations + super-admin) + critical DB & Alembic head check | Blocks readiness/liveness probes until initial startup finishes |
| **Readiness** | `GET /health/ready` | All registered checks with bounded per-check timeout (`XGPU_HEALTH_CHECK_TIMEOUT`, default `2.0s`) | Returns `503` if any `CRITICAL` dependency fails; returns `200` with `status: "DEGRADED"` if only `OPTIONAL` dependencies degrade |

## Dependency Roles & Degradation Policy

### 1. PostgreSQL (`CRITICAL`)
- **Role:** System of record for identity, compute inventory, jobs/attempts/leases, billing ledger,
  and transactional outbox (`outbox`).
- **Check:** Executes `SELECT 1`, verifies `alembic_version` matches the code's expected Alembic
  head revision(s), and refreshes backlog gauges (`xgpu_pending_task_groups`, `xgpu_outbox_backlog`).
- **Outage policy:** Readiness immediately flips to `503 FAIL` so the Kubernetes Service stops
  routing requests to the pod. Liveness stays `200 OK` to avoid pod crash-loops during transient
  database failovers.

### 2. Redis Event Bus (`OPTIONAL`)
- **Role:** Cross-replica pub/sub fan-out for live WebSocket job/server updates (`RedisStreamsBus`).
  Durable domain events are still written transactionally to PostgreSQL `outbox`.
- **Check:** `PING` against Redis (`InMemoryBus` always reports `OK`).
- **Outage policy:** Readiness returns `200 DEGRADED` (`checks.event_bus.status = "DEGRADED"`).
  REST API, scheduling, and agent heartbeats continue operating normally; outbox events accumulate
  safely in PostgreSQL and drain once Redis recovers.

### 3. Object Storage / MinIO (`OPTIONAL`)
- **Role:** S3-compatible artifact and checkpoint storage (presigned URLs for uploads/downloads and
  small reads for result verification).
- **Check:** `bucket_exists` check (`FakeStorage` always reports `OK`).
- **Outage policy:** Readiness returns `200 DEGRADED` (`checks.storage.status = "DEGRADED"`).
  Control plane reads, authentication, and node heartbeats stay available while transfers retry.

### 4. Background Reconciler Loops (`OPTIONAL` + Alerting)
- **Role:** In-process `scheduler`, `outbox`, and `token_cleanup` loops tracked by `LoopTracker`.
- **Staleness detection:** Each loop updates:
  - `xgpu_loop_last_success_timestamp_seconds{loop="..."}`
  - `xgpu_loop_healthy{loop="..."}` (`1` healthy, `0` stalled past `max(30s, interval * XGPU_LOOP_STALE_MULTIPLIER)`)
  - `xgpu_loop_consecutive_errors{loop="..."}`
  - `xgpu_pending_task_groups` and `xgpu_outbox_backlog`
- **Recommended Prometheus alerts:**
  - `XgpuSchedulerStalled`: `xgpu_loop_healthy{loop="scheduler"} == 0` for `1m`
  - `XgpuOutboxStalled`: `xgpu_loop_healthy{loop="outbox"} == 0` for `1m`
  - `XgpuOutboxBacklogGrowing`: `xgpu_outbox_backlog > 500` for `5m`
