# XGPU Control Plane — High Availability, Backup/Restore & Scaling Runbook (O04)

## 1. Control-Plane HA Architecture & Leader Failover

- **Stateless API Replicas**: Run `>= 2` backend pods behind Kubernetes Service/Ingress (Helm chart default `replicaCount: 2`, optional HPA).
- **Scheduler Leader Coordination**: `xgpu.scheduling.reconciler.reconcile` acquires a PostgreSQL transaction-scoped advisory lock (`pg_try_advisory_xact_lock(0x58475055)`).
  - If the active leader crashes or its DB connection drops mid-pass, PostgreSQL automatically aborts the uncommitted transaction and releases the advisory lock immediately.
  - Standby replicas acquire the lock on the next tick without manual intervention.
  - **No double-assignment**: `device_leases` enforces a partial unique index on active GPU leases `(server_id, device_uuid) WHERE active = true`, and `assign_pending` locks candidate `task_groups` with `FOR UPDATE SKIP LOCKED`.
  - **No double-billing**: `allocation_usage` slices are keyed idempotently by `(attempt_id, window_start, window_end)` and advance `attempts.metered_until` inside the same ACID transaction.
- **Transactional Outbox Relay**: `relay_outbox` uses `FOR UPDATE SKIP LOCKED` so multiple replicas can relay concurrently without duplicate lock contention. Published rows older than `retention_days` (default `7`) are pruned in bounded batches of `5,000` via `archive_published_outbox`.

## 2. Backup, PITR & Object Storage Restore (RPO / RTO)

| Tier | Component | Mechanism | Target RPO | Target RTO |
| --- | --- | --- | --- | --- |
| Primary State | PostgreSQL 16 | Continuous WAL archiving (`archive_mode=on` via pgBackRest/WAL-G to encrypted S3) + daily base backup | <= 60 seconds | <= 15 minutes |
| Artifacts | S3 / MinIO | Bucket versioning + cross-region / secondary bucket replication (`mc mirror` / S3 CRR) | <= 5 minutes | <= 15 minutes |
| Event Bus | Redis 7 | Ephemeral fan-out only (source of truth is PostgreSQL `outbox` table) | N/A | <= 2 minutes |

### PostgreSQL PITR Restore Procedure (Isolated Verification Cluster)
1. Provision a clean PostgreSQL 16 instance isolated from production DNS and agent callbacks.
2. Restore the latest base backup and replay WAL to target timestamp (`recovery_target_time`):
   ```bash
   pgbackrest --stanza=xgpu --type=time --target="2026-12-10 12:00:00+00" restore
   ```
3. Run `alembic upgrade head` (idempotent verification) and verify row counts on `jobs`, `attempts`, `allocation_usage`, `credit_entries`, `model_versions`, and `project_resource_quotas`.
4. Point the isolated backend instance at the restored S3/MinIO bucket snapshot and verify `/health/ready` returns `200 OK` and `GET /models/v1/families` / `GET /projects/{id}/quotas` respond cleanly.

## 3. Large Queue Scaling & Fairness Analysis (10k Queued Jobs, Batch Size 500)

- **Reference Hardware Assumptions**: 4 vCPU / 8 GiB RAM PostgreSQL 16, 2x 2 vCPU / 2 GiB backend pods, NVMe storage.
- **500-Group Batch Window Analysis**:
  - `assign_pending` fetches up to `500` `PENDING` task groups ordered by `(Job.priority DESC, Job.created_at ASC, TaskGroup.index ASC)`.
  - **Starvation Mitigation**: If the top 500 rows are blocked on unavailable GPU models or quota, tail jobs in a 10,000-job queue could starve unless unschedulable groups are skipped or fairshare aging / per-pool scheduling is applied.
  - **Recommended Scaling Progression**:
    1. Keep a single reconciler loop until `xgpu_scheduler_pass_duration_seconds` p95 exceeds `500ms` or `xgpu_pending_task_groups` sustains `> 2,000`.
    2. Partition `assign_pending` scans by eligible pool / pending reason cooldown (`last_schedule_attempt_at`) so repeatedly unschedulable head-of-line jobs yield immediately to schedulable tail jobs (verified in `tests/test_s1_f1_p1_gates.py`).
    3. Only extract a dedicated worker/reconciler deployment once p95 pass duration proves DB/CPU contention with API traffic.
