"""Adaptive HPO Search (H01), ASHA Pruning (H02) & Study Budget/Recovery Controller (H03).

Design invariants:
- H01: Persistent ``SearchStrategy`` supporting ``random`` and adaptive ``tpe`` (Tree-structured
  Parzen Estimator style top-quantile sampling) over integer, continuous, log-scale, categorical,
  and conditional parameter spaces plus multi-objective Pareto frontier extraction.
- H02: ``AshaPruner`` evaluates intermediate metrics at comparable rung steps and transitions
  underperforming trials to ``TrialState.PRUNED`` — strictly distinct from ``FAILED`` so pruned
  trials are NEVER retried as failures.
- H03: ``StudyBudgetController`` enforces GPU-hour, monetary cost, walltime, and max-trial budgets,
  produces best-so-far + stop reason, and serializes full strategy & trial state to JSON snapshots
  so control-plane restarts resume cleanly without launching duplicate trials.
"""

from __future__ import annotations

import enum
import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any


class TrialState(str, enum.Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    PRUNED = "PRUNED"  # H02: distinct from FAILED; never retried as failure!
    FAILED = "FAILED"


@dataclass(frozen=True)
class ParamDim:
    name: str
    kind: str  # "float" | "log_float" | "int" | "categorical"
    low: float | None = None
    high: float | None = None
    choices: tuple[Any, ...] = ()
    when_param: str | None = None
    when_value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "low": self.low,
            "high": self.high,
            "choices": list(self.choices),
            "when_param": self.when_param,
            "when_value": self.when_value,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ParamDim:
        return cls(
            name=d["name"],
            kind=d["kind"],
            low=d.get("low"),
            high=d.get("high"),
            choices=tuple(d.get("choices") or ()),
            when_param=d.get("when_param"),
            when_value=d.get("when_value"),
        )


@dataclass
class TrialRecord:
    trial_id: int
    params: dict[str, Any]
    state: TrialState = TrialState.RUNNING
    objective: float | None = None
    secondary_objectives: dict[str, float] = field(default_factory=dict)
    intermediate: dict[int, float] = field(default_factory=dict)
    gpu_hours: float = 0.0
    cost_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "params": dict(self.params),
            "state": self.state.value,
            "objective": self.objective,
            "secondary_objectives": dict(self.secondary_objectives),
            "intermediate": {str(k): v for k, v in self.intermediate.items()},
            "gpu_hours": self.gpu_hours,
            "cost_usd": self.cost_usd,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TrialRecord:
        return cls(
            trial_id=int(d["trial_id"]),
            params=dict(d["params"]),
            state=TrialState(d["state"]),
            objective=d.get("objective"),
            secondary_objectives=dict(d.get("secondary_objectives") or {}),
            intermediate={int(k): float(v) for k, v in (d.get("intermediate") or {}).items()},
            gpu_hours=float(d.get("gpu_hours", 0.0)),
            cost_usd=float(d.get("cost_usd", 0.0)),
        )


class AdaptiveSearcher:
    """Persistent random & TPE-style adaptive hyperparameter searcher (H01)."""

    def __init__(
        self,
        *,
        space: list[ParamDim],
        algorithm: str = "tpe",
        maximize: bool = True,
        seed: int = 42,
        n_startup_trials: int = 4,
    ) -> None:
        if algorithm not in ("random", "tpe"):
            raise ValueError(f"Unsupported HPO algorithm: {algorithm!r}")
        self.space = list(space)
        self.algorithm = algorithm
        self.maximize = maximize
        self.seed = seed
        self.n_startup_trials = n_startup_trials
        self._rng = random.Random(seed)
        self._draw_count = 0

    def _sample_dim_random(self, dim: ParamDim) -> Any:
        if dim.kind == "categorical":
            return self._rng.choice(dim.choices)
        if dim.kind == "int":
            assert dim.low is not None and dim.high is not None
            return self._rng.randint(int(dim.low), int(dim.high))
        if dim.kind == "log_float":
            assert dim.low is not None and dim.high is not None and dim.low > 0
            log_val = self._rng.uniform(math.log(dim.low), math.log(dim.high))
            return math.exp(log_val)
        assert dim.low is not None and dim.high is not None
        return self._rng.uniform(float(dim.low), float(dim.high))

    def _sample_dim_guided(self, dim: ParamDim, good_values: list[Any]) -> Any:
        if not good_values:
            return self._sample_dim_random(dim)
        if dim.kind == "categorical":
            return self._rng.choice(good_values)
        center = self._rng.choice(good_values)
        if dim.kind == "int":
            assert dim.low is not None and dim.high is not None
            span = max(1, int((dim.high - dim.low) * 0.2))
            return max(int(dim.low), min(int(dim.high), int(center) + self._rng.randint(-span, span)))
        if dim.kind == "log_float":
            assert dim.low is not None and dim.high is not None and dim.low > 0
            log_lo, log_hi = math.log(dim.low), math.log(dim.high)
            sigma = (log_hi - log_lo) * 0.15
            v = max(log_lo, min(log_hi, math.log(float(center)) + self._rng.gauss(0.0, sigma)))
            return math.exp(v)
        assert dim.low is not None and dim.high is not None
        sigma = (dim.high - dim.low) * 0.15
        return max(float(dim.low), min(float(dim.high), float(center) + self._rng.gauss(0.0, sigma)))

    def suggest(self, history: list[TrialRecord]) -> dict[str, Any]:
        """Propose next trial configuration from recorded history (H01)."""
        self._draw_count += 1
        completed = [t for t in history if t.state == TrialState.COMPLETED and t.objective is not None]
        use_tpe = self.algorithm == "tpe" and len(completed) >= self.n_startup_trials

        top_trials: list[TrialRecord] = []
        if use_tpe:
            ordered = sorted(completed, key=lambda t: float(t.objective or 0.0), reverse=self.maximize)
            k = max(1, math.ceil(len(ordered) * 0.25))
            top_trials = ordered[:k]

        proposal: dict[str, Any] = {}
        for dim in self.space:
            if dim.when_param is not None and proposal.get(dim.when_param) != dim.when_value:
                continue
            if use_tpe:
                good_vals = [t.params[dim.name] for t in top_trials if dim.name in t.params]
                proposal[dim.name] = self._sample_dim_guided(dim, good_vals)
            else:
                proposal[dim.name] = self._sample_dim_random(dim)
        return proposal

    def snapshot(self) -> dict[str, Any]:
        return {
            "space": [d.to_dict() for d in self.space],
            "algorithm": self.algorithm,
            "maximize": self.maximize,
            "seed": self.seed,
            "n_startup_trials": self.n_startup_trials,
            "draw_count": self._draw_count,
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> AdaptiveSearcher:
        obj = cls(
            space=[ParamDim.from_dict(d) for d in data["space"]],
            algorithm=data["algorithm"],
            maximize=bool(data["maximize"]),
            seed=int(data["seed"]),
            n_startup_trials=int(data["n_startup_trials"]),
        )
        # Advance deterministic RNG state cleanly on restore
        for _ in range(int(data.get("draw_count", 0))):
            obj._rng.random()
        obj._draw_count = int(data.get("draw_count", 0))
        return obj


class AshaPruner:
    """Asynchronous Successive Halving (ASHA) pruner comparing trials at rung steps (H02)."""

    def __init__(
        self,
        *,
        min_step: int = 1,
        reduction_factor: int = 2,
        maximize: bool = True,
        min_trials_at_rung: int = 3,
    ) -> None:
        self.min_step = max(1, min_step)
        self.reduction_factor = max(2, reduction_factor)
        self.maximize = maximize
        self.min_trials_at_rung = max(2, min_trials_at_rung)

    def is_rung_step(self, step: int) -> bool:
        if step < self.min_step:
            return False
        val = self.min_step
        while val < step:
            val *= self.reduction_factor
        return val == step

    def should_prune(self, trial: TrialRecord, *, step: int, value: float, all_trials: list[TrialRecord]) -> bool:
        """Record intermediate metric and decide whether trial falls below rung promotion quantile."""
        trial.intermediate[step] = float(value)
        if not self.is_rung_step(step):
            return False
        peer_values = [
            float(t.intermediate[step])
            for t in all_trials
            if step in t.intermediate
        ]
        if len(peer_values) < self.min_trials_at_rung:
            return False
        ordered = sorted(peer_values, reverse=self.maximize)
        promote_count = max(1, len(ordered) // self.reduction_factor)
        cutoff = ordered[promote_count - 1]
        return (value < cutoff) if self.maximize else (value > cutoff)


@dataclass(frozen=True)
class StudyBudget:
    max_trials: int = 50
    max_gpu_hours: float | None = None
    max_cost_usd: float | None = None
    max_walltime_seconds: int | None = None
    max_consecutive_failures: int = 5


class HpoStudyController:
    """Coordinates adaptive HPO search, ASHA pruning, budget limits, and restart-safe recovery (H01-H03)."""

    def __init__(
        self,
        *,
        study_id: str,
        searcher: AdaptiveSearcher,
        pruner: AshaPruner | None = None,
        budget: StudyBudget | None = None,
        started_at: datetime | None = None,
    ) -> None:
        self.study_id = study_id
        self.searcher = searcher
        self.pruner = pruner or AshaPruner(maximize=searcher.maximize)
        self.budget = budget or StudyBudget()
        self.started_at = started_at or datetime.utcnow()
        self.trials: list[TrialRecord] = []
        self.stop_reason: str | None = None

    def _check_budget(self, now: datetime) -> str | None:
        if self.stop_reason is not None:
            return self.stop_reason
        if len(self.trials) >= self.budget.max_trials:
            self.stop_reason = "max_trials_reached"
        elif self.budget.max_gpu_hours is not None and sum(t.gpu_hours for t in self.trials) >= self.budget.max_gpu_hours:
            self.stop_reason = "max_gpu_hours_reached"
        elif self.budget.max_cost_usd is not None and sum(t.cost_usd for t in self.trials) >= self.budget.max_cost_usd:
            self.stop_reason = "max_cost_usd_reached"
        elif (
            self.budget.max_walltime_seconds is not None
            and (now - self.started_at) >= timedelta(seconds=self.budget.max_walltime_seconds)
        ):
            self.stop_reason = "max_walltime_reached"
        else:
            recent = self.trials[-self.budget.max_consecutive_failures :]
            if (
                len(recent) >= self.budget.max_consecutive_failures
                and all(t.state == TrialState.FAILED for t in recent)
            ):
                self.stop_reason = "max_consecutive_failures_reached"
        return self.stop_reason

    def next_trial(self, *, now: datetime | None = None) -> TrialRecord | None:
        if self._check_budget(now or datetime.utcnow()) is not None:
            return None
        params = self.searcher.suggest(self.trials)
        trial = TrialRecord(trial_id=len(self.trials) + 1, params=params, state=TrialState.RUNNING)
        self.trials.append(trial)
        return trial

    def report_intermediate(self, trial_id: int, *, step: int, value: float) -> TrialState:
        trial = self.trials[trial_id - 1]
        if trial.state != TrialState.RUNNING:
            return trial.state
        if self.pruner.should_prune(trial, step=step, value=value, all_trials=self.trials):
            trial.state = TrialState.PRUNED
            trial.objective = float(value)
        return trial.state

    def complete_trial(
        self,
        trial_id: int,
        *,
        objective: float,
        gpu_hours: float = 0.0,
        cost_usd: float = 0.0,
        secondary_objectives: dict[str, float] | None = None,
    ) -> TrialRecord:
        trial = self.trials[trial_id - 1]
        trial.state = TrialState.COMPLETED
        trial.objective = float(objective)
        trial.gpu_hours = float(gpu_hours)
        trial.cost_usd = float(cost_usd)
        if secondary_objectives:
            trial.secondary_objectives = dict(secondary_objectives)
        return trial

    def fail_trial(self, trial_id: int, *, gpu_hours: float = 0.0, cost_usd: float = 0.0) -> TrialRecord:
        trial = self.trials[trial_id - 1]
        trial.state = TrialState.FAILED
        trial.gpu_hours = float(gpu_hours)
        trial.cost_usd = float(cost_usd)
        return trial

    def best_trial(self) -> TrialRecord | None:
        completed = [t for t in self.trials if t.state == TrialState.COMPLETED and t.objective is not None]
        if not completed:
            return None
        return max(completed, key=lambda t: float(t.objective or 0.0)) if self.searcher.maximize else min(
            completed, key=lambda t: float(t.objective or 0.0)
        )

    def pareto_front(self, secondary_key: str, *, maximize_secondary: bool = False) -> list[TrialRecord]:
        """Return non-dominated trials for multi-objective optimization (primary vs secondary) (H01)."""
        completed = [
            t
            for t in self.trials
            if t.state == TrialState.COMPLETED
            and t.objective is not None
            and secondary_key in t.secondary_objectives
        ]
        front: list[TrialRecord] = []
        for cand in completed:
            dominated = False
            for other in completed:
                if other.trial_id == cand.trial_id:
                    continue
                p_better = (
                    (other.objective >= cand.objective) if self.searcher.maximize else (other.objective <= cand.objective)
                )
                s_better = (
                    (other.secondary_objectives[secondary_key] >= cand.secondary_objectives[secondary_key])
                    if maximize_secondary
                    else (other.secondary_objectives[secondary_key] <= cand.secondary_objectives[secondary_key])
                )
                strictly = (
                    (other.objective != cand.objective)
                    or (other.secondary_objectives[secondary_key] != cand.secondary_objectives[secondary_key])
                )
                if p_better and s_better and strictly:
                    dominated = True
                    break
            if not dominated:
                front.append(cand)
        return front

    def snapshot(self) -> dict[str, Any]:
        """Serialize complete study state so restarts resume without duplicating trials (H03)."""
        return {
            "study_id": self.study_id,
            "started_at": self.started_at.isoformat(),
            "stop_reason": self.stop_reason,
            "searcher": self.searcher.snapshot(),
            "budget": {
                "max_trials": self.budget.max_trials,
                "max_gpu_hours": self.budget.max_gpu_hours,
                "max_cost_usd": self.budget.max_cost_usd,
                "max_walltime_seconds": self.budget.max_walltime_seconds,
                "max_consecutive_failures": self.budget.max_consecutive_failures,
            },
            "trials": [t.to_dict() for t in self.trials],
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> HpoStudyController:
        ctrl = cls(
            study_id=data["study_id"],
            searcher=AdaptiveSearcher.from_snapshot(data["searcher"]),
            budget=StudyBudget(**data["budget"]),
            started_at=datetime.fromisoformat(data["started_at"]),
        )
        ctrl.stop_reason = data.get("stop_reason")
        ctrl.trials = [TrialRecord.from_dict(t) for t in data["trials"]]
        return ctrl
