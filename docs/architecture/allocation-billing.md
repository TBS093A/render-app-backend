# Allocation-Based Billing & Provider Cost Reconciliation (B01)

## Overview

XGPU preserves the append-only `credit_entries` ledger and `attempts.metered_until` watermark
while replacing whole-host GPU billing with **allocated-device billing** backed by versioned
`RateCard`s, immutable per-attempt `PriceSnapshot`s, and idempotent `AllocationUsage` slices.

## Key Invariants

1. **Allocated-GPU accuracy**: A 1-GPU job scheduled on an 8-GPU host reserves 1 UUID via
   `DeviceLease` (`attempt.allocated_gpu_uuids`) and is billed strictly for **1 GPU** — never for
   the 7 unallocated GPUs on the host.
2. **Versioned `RateCard` & `PriceSnapshot`**: Active rate cards match by specificity
   `(provider_user_id, pool_id, gpu_sku)` and monotonically increment `version` per card name.
   First metering locks a `PriceSnapshot` onto the `Attempt`, so mid-run rate updates never
   retroactively alter in-flight jobs.
3. **Provider cost vs user charge**: Every `AllocationUsage` slice explicitly records
   `user_charge`, `provider_cost`, and `platform_margin = user_charge - provider_cost`.
4. **Idempotent reconciliation**: `AllocationUsage` enforces
   `UNIQUE(attempt_id, period_start, period_end)` alongside `attempts.metered_until`, so replaying
   the reconciler never double-bills.
