"""FinOps Consumption Reporting, Idle Fleet Cost & Chargeback CSV Export (Stage F1: B03).

Design invariants (per B03):
- Aggregates GPU-hours, actual vs estimated cost, provider/SKU breakdowns, per-experiment &
  per-model-version cost attribution, and idle fleet cost.
- Project consumption totals strictly reconcile with the sum of underlying usage ledger entries
  in the requested time window.
- Exports clean RFC-4180 CSV chargeback reports for external FinOps/billing ingestion.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class UsageCostRecord:
    record_id: str
    project_id: int
    provider: str
    sku_id: str
    gpu_hours: float
    actual_cost_usd: Decimal
    estimated_cost_usd: Decimal
    recorded_at: datetime
    experiment_id: str | None = None
    model_version_id: str | None = None
    sweep_id: str | None = None


@dataclass(frozen=True)
class FleetIdleRecord:
    pool_id: str
    provider: str
    sku_id: str
    idle_gpu_hours: float
    idle_cost_usd: Decimal
    recorded_at: datetime


class FinOpsReportingService:
    """Computes ledger-reconciled FinOps consumption reports, chargeback & CSV exports (B03)."""

    def __init__(self) -> None:
        self._usage: list[UsageCostRecord] = []
        self._idle: list[FleetIdleRecord] = []

    def add_usage(self, rec: UsageCostRecord) -> None:
        self._usage.append(rec)

    def add_idle(self, rec: FleetIdleRecord) -> None:
        self._idle.append(rec)

    def project_report(
        self,
        *,
        project_id: int,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        rows = [
            r
            for r in self._usage
            if r.project_id == project_id and start <= r.recorded_at <= end
        ]
        total_actual = sum((r.actual_cost_usd for r in rows), Decimal("0"))
        total_estimated = sum((r.estimated_cost_usd for r in rows), Decimal("0"))
        total_gpu_hours = sum(r.gpu_hours for r in rows)

        by_sku: dict[str, dict[str, Any]] = {}
        by_experiment: dict[str, Decimal] = {}
        by_model_version: dict[str, Decimal] = {}

        for r in rows:
            sku_key = f"{r.provider}/{r.sku_id}"
            bucket = by_sku.setdefault(sku_key, {"gpu_hours": 0.0, "actual_cost_usd": Decimal("0")})
            bucket["gpu_hours"] += r.gpu_hours
            bucket["actual_cost_usd"] += r.actual_cost_usd
            if r.experiment_id:
                by_experiment[r.experiment_id] = by_experiment.get(r.experiment_id, Decimal("0")) + r.actual_cost_usd
            if r.model_version_id:
                by_model_version[r.model_version_id] = (
                    by_model_version.get(r.model_version_id, Decimal("0")) + r.actual_cost_usd
                )

        idle_rows = [i for i in self._idle if start <= i.recorded_at <= end]
        idle_cost = sum((i.idle_cost_usd for i in idle_rows), Decimal("0"))
        idle_gpu_hours = sum(i.idle_gpu_hours for i in idle_rows)

        return {
            "project_id": project_id,
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "record_count": len(rows),
            "total_gpu_hours": round(total_gpu_hours, 4),
            "total_actual_cost_usd": str(total_actual),
            "total_estimated_cost_usd": str(total_estimated),
            "variance_usd": str(total_actual - total_estimated),
            "by_sku": {
                k: {"gpu_hours": round(v["gpu_hours"], 4), "actual_cost_usd": str(v["actual_cost_usd"])}
                for k, v in by_sku.items()
            },
            "by_experiment_usd": {k: str(v) for k, v in by_experiment.items()},
            "by_model_version_usd": {k: str(v) for k, v in by_model_version.items()},
            "fleet_idle_gpu_hours": round(idle_gpu_hours, 4),
            "fleet_idle_cost_usd": str(idle_cost),
        }

    def export_chargeback_csv(self, *, start: datetime, end: datetime) -> str:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "record_id",
                "project_id",
                "provider",
                "sku_id",
                "gpu_hours",
                "actual_cost_usd",
                "estimated_cost_usd",
                "experiment_id",
                "model_version_id",
                "recorded_at",
            ]
        )
        for r in self._usage:
            if start <= r.recorded_at <= end:
                writer.writerow(
                    [
                        r.record_id,
                        r.project_id,
                        r.provider,
                        r.sku_id,
                        f"{r.gpu_hours:.4f}",
                        str(r.actual_cost_usd),
                        str(r.estimated_cost_usd),
                        r.experiment_id or "",
                        r.model_version_id or "",
                        r.recorded_at.isoformat(),
                    ]
                )
        return buf.getvalue()
