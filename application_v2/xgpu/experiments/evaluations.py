"""Model Evaluation Runs, Baseline Comparison & Promotion Criteria Gates (Stage T2: M05).

Design invariants (per M05):
- Every ``ModelEvaluationRun`` pins an immutable ``model_version_id``, ``benchmark_id`` +
  ``benchmark_version``, and ``dataset_version_id``.
- Project-defined quality and safety thresholds (e.g. min accuracy/MMLU, max toxicity/hallucination)
  and optional regression bounds vs a baseline model version gate promotion to ``PRODUCTION``.
- Models failing evaluation criteria are strictly blocked from promotion with structured reasons.
"""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class MetricDirection(str, enum.Enum):
    HIGHER_IS_BETTER = "HIGHER_IS_BETTER"
    LOWER_IS_BETTER = "LOWER_IS_BETTER"


@dataclass(frozen=True)
class MetricThreshold:
    metric_name: str
    direction: MetricDirection
    threshold: float
    max_regression_vs_baseline: float | None = None
    is_safety_metric: bool = False


@dataclass(frozen=True)
class PromotionCriteria:
    criteria_id: str
    project_id: int
    benchmark_id: str
    benchmark_version: str
    thresholds: tuple[MetricThreshold, ...]


@dataclass(frozen=True)
class ModelEvaluationRun:
    eval_id: str
    project_id: int
    model_version_id: str
    benchmark_id: str
    benchmark_version: str
    dataset_version_id: str
    metrics: dict[str, float]
    baseline_eval_id: str | None
    passed: bool
    deltas_vs_baseline: dict[str, float]
    failure_reasons: tuple[str, ...]
    created_at: datetime = field(default_factory=datetime.utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": self.eval_id,
            "project_id": self.project_id,
            "model_version_id": self.model_version_id,
            "benchmark_id": self.benchmark_id,
            "benchmark_version": self.benchmark_version,
            "dataset_version_id": self.dataset_version_id,
            "metrics": dict(self.metrics),
            "baseline_eval_id": self.baseline_eval_id,
            "passed": self.passed,
            "deltas_vs_baseline": dict(self.deltas_vs_baseline),
            "failure_reasons": list(self.failure_reasons),
            "created_at": self.created_at.isoformat(),
        }


class ModelPromotionGateError(PermissionError):
    """Raised when attempting to promote a ModelVersion that failed M05 evaluation criteria."""


class ModelEvaluationService:
    """Evaluates immutable ModelVersions against versioned benchmarks & gates promotion (M05)."""

    def __init__(self) -> None:
        self._evals: dict[str, ModelEvaluationRun] = {}

    def record_evaluation(
        self,
        *,
        project_id: int,
        model_version_id: str,
        dataset_version_id: str,
        metrics: dict[str, float],
        criteria: PromotionCriteria,
        baseline_eval_id: str | None = None,
    ) -> ModelEvaluationRun:
        baseline = self._evals.get(baseline_eval_id) if baseline_eval_id else None
        failures: list[str] = []
        deltas: dict[str, float] = {}

        for rule in criteria.thresholds:
            if rule.metric_name not in metrics:
                failures.append(f"missing required metric {rule.metric_name!r}")
                continue
            val = float(metrics[rule.metric_name])
            if rule.direction == MetricDirection.HIGHER_IS_BETTER:
                if val < rule.threshold:
                    failures.append(
                        f"{'safety ' if rule.is_safety_metric else ''}metric {rule.metric_name}={val:.4f} < {rule.threshold:.4f}"
                    )
            else:
                if val > rule.threshold:
                    failures.append(
                        f"{'safety ' if rule.is_safety_metric else ''}metric {rule.metric_name}={val:.4f} > {rule.threshold:.4f}"
                    )

            if baseline is not None and rule.metric_name in baseline.metrics:
                base_val = float(baseline.metrics[rule.metric_name])
                delta = val - base_val
                deltas[rule.metric_name] = round(delta, 6)
                if rule.max_regression_vs_baseline is not None:
                    regressed = (
                        (-delta > rule.max_regression_vs_baseline)
                        if rule.direction == MetricDirection.HIGHER_IS_BETTER
                        else (delta > rule.max_regression_vs_baseline)
                    )
                    if regressed:
                        failures.append(
                            f"metric {rule.metric_name} regressed vs baseline ({val:.4f} vs {base_val:.4f})"
                        )

        run = ModelEvaluationRun(
            eval_id=f"meval-{uuid.uuid4().hex[:10]}",
            project_id=project_id,
            model_version_id=model_version_id,
            benchmark_id=criteria.benchmark_id,
            benchmark_version=criteria.benchmark_version,
            dataset_version_id=dataset_version_id,
            metrics=dict(metrics),
            baseline_eval_id=baseline.eval_id if baseline else None,
            passed=(len(failures) == 0),
            deltas_vs_baseline=deltas,
            failure_reasons=tuple(failures),
        )
        self._evals[run.eval_id] = run
        return run

    def verify_promotion_gate(self, *, model_version_id: str, eval_id: str) -> ModelEvaluationRun:
        run = self._evals.get(eval_id)
        if run is None or run.model_version_id != model_version_id:
            raise KeyError(f"Evaluation {eval_id!r} not found for model version {model_version_id!r}")
        if not run.passed:
            raise ModelPromotionGateError(
                f"Promotion of model {model_version_id!r} blocked by eval {eval_id}: "
                + "; ".join(run.failure_reasons)
            )
        return run
