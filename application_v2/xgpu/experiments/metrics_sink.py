"""MetricSink Port and PostgreSQL Idempotent Batched Time-Series Adapter with Downsampling (Stage T1: M02)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from xgpu.experiments.models import ExperimentRun, RunMetric


@dataclass(frozen=True)
class MetricPoint:
    name: str
    step: int
    value: float
    rank: int = 0
    recorded_at: datetime | None = None


class MetricSinkPort(Protocol):
    """Port for high-volume structured training metrics (never stored inside Job.result, M02)."""

    def ingest_batch(self, db: Session, *, run_id: str, points: list[MetricPoint]) -> int: ...
    def query_series(
        self,
        db: Session,
        *,
        run_id: str,
        name: str,
        rank: int | None = None,
        max_points: int | None = 500,
    ) -> dict[str, Any]: ...


class PostgresMetricSink:
    """PostgreSQL MetricSink using ON CONFLICT DO NOTHING for restart-safe idempotent batching and downsampling."""

    def ingest_batch(self, db: Session, *, run_id: str, points: list[MetricPoint]) -> int:
        if not points:
            return 0
        now = datetime.utcnow()
        # Deduplicate within the incoming batch itself (last-write or first-write deterministic)
        deduped: dict[tuple[str, int, int], MetricPoint] = {}
        for p in points:
            deduped[(p.name, p.step, p.rank)] = p

        rows = [
            {
                "run_id": run_id,
                "name": p.name,
                "step": p.step,
                "rank": p.rank,
                "value": float(p.value),
                "recorded_at": p.recorded_at or now,
            }
            for p in deduped.values()
        ]
        stmt = (
            pg_insert(RunMetric)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["run_id", "name", "step", "rank"])
        )
        res = db.execute(stmt)

        # Update run summary_metrics with latest rank-0 (or lowest rank) values for quick comparison
        run = db.get(ExperimentRun, run_id)
        if run is not None:
            summary = dict(run.summary_metrics or {})
            for p in sorted(deduped.values(), key=lambda x: (x.step, -x.rank)):
                summary[p.name] = float(p.value)
            run.summary_metrics = summary
            run.updated_at = now
        db.flush()
        return int(res.rowcount or 0)

    def query_series(
        self,
        db: Session,
        *,
        run_id: str,
        name: str,
        rank: int | None = None,
        max_points: int | None = 500,
    ) -> dict[str, Any]:
        q = db.query(RunMetric).filter(RunMetric.run_id == run_id, RunMetric.name == name)
        if rank is not None:
            q = q.filter(RunMetric.rank == rank)
        rows = q.order_by(RunMetric.step.asc(), RunMetric.rank.asc()).all()
        total_points = len(rows)

        downsampled = False
        selected = rows
        if max_points is not None and max_points > 0 and total_points > max_points:
            # Uniform stride preserving exact first and last points for clean curve rendering
            stride = max(1, (total_points - 1) // max(1, max_points - 1))
            selected = rows[::stride]
            if selected[-1].id != rows[-1].id:
                selected.append(rows[-1])
            downsampled = True

        return {
            "run_id": run_id,
            "name": name,
            "rank": rank,
            "total_points": total_points,
            "returned_points": len(selected),
            "downsampled": downsampled,
            "points": [
                {
                    "step": r.step,
                    "rank": r.rank,
                    "value": r.value,
                    "recorded_at": r.recorded_at.isoformat(),
                }
                for r in selected
            ],
        }
