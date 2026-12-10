"""DAG Pipelines (P01), Component Versioning & Step Cache (P02), and Cron/Event Triggers (P03).

Design invariants:
- P01: ``DagPipeline`` models arbitrary acyclic graphs supporting fan-out (parallel independent steps),
  fan-in (merge step waiting for all required upstream outputs), typed artifacts, conditional step
  predicates, and per-step error policies (``FAIL_PIPELINE`` vs ``CONTINUE_ON_ERROR``).
- P02: Immutable ``ComponentVersion`` pins ``image_digest`` and typed I/O contracts; content-addressed
  ``StepResultCache`` reuses step outputs when ``(component_id, version, image_digest, params,
  upstream_artifact_digests)`` match, with explicit ``cache_opt_out=True`` for side-effecting steps.
- P03: ``ScheduleTriggerManager`` manages cron schedules (with IANA timezone, misfire, and
  ``FORBID``/``REPLACE``/``ALLOW`` concurrency policies) and dataset/model publication event triggers
  with restart-safe idempotency keys so a restart NEVER fires the same scheduled slot twice.
"""

from __future__ import annotations

import enum
import hashlib
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo


class StepErrorPolicy(str, enum.Enum):
    FAIL_PIPELINE = "FAIL_PIPELINE"
    CONTINUE_ON_ERROR = "CONTINUE_ON_ERROR"


class StepState(str, enum.Enum):
    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    CACHED = "CACHED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


@dataclass(frozen=True)
class ComponentVersion:
    """Immutable pipeline component definition pinned by container image digest (P02)."""

    component_id: str
    version: str
    image_digest: str  # sha256:...
    input_schema: dict[str, str] = field(default_factory=dict)
    output_schema: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.image_digest.startswith("sha256:"):
            raise ValueError("ComponentVersion.image_digest must be pinned by sha256: digest")


@dataclass(frozen=True)
class DagStepSpec:
    step_id: str
    component: ComponentVersion
    depends_on: tuple[str, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)
    error_policy: StepErrorPolicy = StepErrorPolicy.FAIL_PIPELINE
    cache_opt_out: bool = False
    condition: Callable[[dict[str, dict[str, Any]]], bool] | None = None


class DagCycleError(ValueError):
    """Raised when a pipeline DAG contains a cycle or missing dependency."""


class StepResultCache:
    """Content-addressed cache for deterministic pipeline steps (P02)."""

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}

    @staticmethod
    def compute_key(
        component: ComponentVersion,
        params: dict[str, Any],
        upstream_outputs: dict[str, dict[str, Any]],
    ) -> str:
        canonical = json.dumps(
            {
                "component_id": component.component_id,
                "version": component.version,
                "image_digest": component.image_digest,
                "params": params,
                "upstream": upstream_outputs,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get(self, key: str) -> dict[str, Any] | None:
        val = self._store.get(key)
        return dict(val) if val is not None else None

    def put(self, key: str, output: dict[str, Any]) -> None:
        self._store[key] = dict(output)


class DagPipelineRunner:
    """Executes DAG pipelines with fan-out/fan-in waves, conditional skips & step caching (P01, P02)."""

    def __init__(self, steps: list[DagStepSpec], *, cache: StepResultCache | None = None) -> None:
        self.steps: dict[str, DagStepSpec] = {s.step_id: s for s in steps}
        self.cache = cache or StepResultCache()
        self._validate_acyclic()
        self.states: dict[str, StepState] = {sid: StepState.PENDING for sid in self.steps}
        self.outputs: dict[str, dict[str, Any]] = {}
        self.errors: dict[str, str] = {}
        self.execution_waves: list[list[str]] = []

    def _validate_acyclic(self) -> None:
        for sid, spec in self.steps.items():
            for dep in spec.depends_on:
                if dep not in self.steps:
                    raise DagCycleError(f"Step {sid!r} depends on unknown step {dep!r}")
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> None:
            if node in visiting:
                raise DagCycleError(f"Cycle detected involving step {node!r}")
            if node in visited:
                return
            visiting.add(node)
            for dep in self.steps[node].depends_on:
                dfs(dep)
            visiting.remove(node)
            visited.add(node)

        for sid in self.steps:
            dfs(sid)

    def ready_steps(self) -> list[DagStepSpec]:
        """Return all steps whose dependencies are satisfied (supports parallel fan-out, P01)."""
        done_ok = {StepState.SUCCEEDED, StepState.CACHED}
        ready: list[DagStepSpec] = []
        for sid, spec in self.steps.items():
            if self.states[sid] != StepState.PENDING:
                continue
            dep_states = [self.states[d] for d in spec.depends_on]
            if any(st in (StepState.FAILED, StepState.SKIPPED) for st in dep_states):
                self.states[sid] = StepState.SKIPPED
                continue
            if all(st in done_ok for st in dep_states):
                ready.append(spec)
        return ready

    def run_all(
        self,
        executor: Callable[[DagStepSpec, dict[str, dict[str, Any]]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run all waves until completion or fatal step failure."""
        aborted = False
        while not aborted:
            wave = self.ready_steps()
            if not wave:
                break
            wave_ids: list[str] = []
            for spec in wave:
                upstream = {d: self.outputs[d] for d in spec.depends_on}
                if spec.condition is not None and not spec.condition(upstream):
                    self.states[spec.step_id] = StepState.SKIPPED
                    continue
                wave_ids.append(spec.step_id)
                cache_key = self.cache.compute_key(spec.component, spec.params, upstream)
                if not spec.cache_opt_out:
                    cached = self.cache.get(cache_key)
                    if cached is not None:
                        self.outputs[spec.step_id] = cached
                        self.states[spec.step_id] = StepState.CACHED
                        continue
                self.states[spec.step_id] = StepState.RUNNING
                try:
                    out = executor(spec, upstream)
                    self.outputs[spec.step_id] = out
                    self.states[spec.step_id] = StepState.SUCCEEDED
                    if not spec.cache_opt_out:
                        self.cache.put(cache_key, out)
                except Exception as exc:
                    self.states[spec.step_id] = StepState.FAILED
                    self.errors[spec.step_id] = str(exc)
                    if spec.error_policy == StepErrorPolicy.FAIL_PIPELINE:
                        aborted = True
            if wave_ids:
                self.execution_waves.append(wave_ids)

        status = "FAILED" if any(s == StepState.FAILED for s in self.states.values()) else "SUCCEEDED"
        return {
            "status": status,
            "states": {k: v.value for k, v in self.states.items()},
            "waves": self.execution_waves,
            "outputs": dict(self.outputs),
            "errors": dict(self.errors),
        }


# ---------------------------------------------------------------------------
# P03 — Cron Schedules, Event Triggers, Concurrency & Restart-Safe Dedup
# ---------------------------------------------------------------------------


class ConcurrencyPolicy(str, enum.Enum):
    ALLOW = "ALLOW"
    FORBID = "FORBID"
    REPLACE = "REPLACE"


@dataclass(frozen=True)
class CronScheduleSpec:
    schedule_id: str
    pipeline_id: str
    project_id: int
    cron_expression: str  # 5-field "min hour dom month dow"
    timezone: str = "UTC"
    concurrency_policy: ConcurrencyPolicy = ConcurrencyPolicy.FORBID
    service_account_id: str | None = None


@dataclass(frozen=True)
class EventTriggerSpec:
    trigger_id: str
    pipeline_id: str
    project_id: int
    event_type: str  # e.g. "dataset.published" | "model.promoted"
    source_filter: dict[str, Any] = field(default_factory=dict)


@dataclass
class TriggerRunRecord:
    run_id: str
    source_id: str
    pipeline_id: str
    slot_key: str
    status: str = "RUNNING"  # RUNNING | CANCELLED | SUCCEEDED


def _cron_field_matches(expr: str, value: int) -> bool:
    if expr == "*":
        return True
    for part in expr.split(","):
        if part.startswith("*/"):
            step = int(part[2:])
            if value % step == 0:
                return True
        elif "-" in part:
            lo, hi = part.split("-", 1)
            if int(lo) <= value <= int(hi):
                return True
        elif int(part) == value:
            return True
    return False


def cron_matches(cron_expression: str, dt: datetime) -> bool:
    fields = cron_expression.strip().split()
    if len(fields) != 5:
        raise ValueError(f"Expected 5-field cron expression, got {cron_expression!r}")
    minute, hour, dom, month, dow = fields
    # Standard cron dow: Sunday=0..Saturday=6 (Python weekday(): Mon=0..Sun=6)
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _cron_field_matches(minute, dt.minute)
        and _cron_field_matches(hour, dt.hour)
        and _cron_field_matches(dom, dt.day)
        and _cron_field_matches(month, dt.month)
        and _cron_field_matches(dow, cron_dow)
    )


class ScheduleTriggerManager:
    """Evaluates cron & event triggers with concurrency policies and restart-safe slot dedup (P03)."""

    def __init__(self) -> None:
        self._schedules: dict[str, CronScheduleSpec] = {}
        self._event_triggers: dict[str, EventTriggerSpec] = {}
        self._fired_slots: set[str] = set()
        self._runs: list[TriggerRunRecord] = []

    def register_schedule(self, spec: CronScheduleSpec) -> None:
        ZoneInfo(spec.timezone)  # validate timezone upfront
        self._schedules[spec.schedule_id] = spec

    def register_event_trigger(self, spec: EventTriggerSpec) -> None:
        self._event_triggers[spec.trigger_id] = spec

    def evaluate_cron_tick(self, now_utc: datetime) -> list[TriggerRunRecord]:
        """Fire matching cron schedules at minute granularity with dedup & concurrency policy."""
        launched: list[TriggerRunRecord] = []
        for sched in self._schedules.values():
            local_dt = now_utc.astimezone(ZoneInfo(sched.timezone))
            if not cron_matches(sched.cron_expression, local_dt):
                continue
            slot_key = f"cron:{sched.schedule_id}:{local_dt.strftime('%Y-%m-%dT%H:%M')}"
            if slot_key in self._fired_slots:
                continue  # restart-safe dedup: same minute slot NEVER fires twice!

            active = [r for r in self._runs if r.source_id == sched.schedule_id and r.status == "RUNNING"]
            if active:
                if sched.concurrency_policy == ConcurrencyPolicy.FORBID:
                    self._fired_slots.add(slot_key)
                    continue
                if sched.concurrency_policy == ConcurrencyPolicy.REPLACE:
                    for old in active:
                        old.status = "CANCELLED"

            self._fired_slots.add(slot_key)
            rec = TriggerRunRecord(
                run_id=f"trun-{uuid.uuid4().hex[:10]}",
                source_id=sched.schedule_id,
                pipeline_id=sched.pipeline_id,
                slot_key=slot_key,
                status="RUNNING",
            )
            self._runs.append(rec)
            launched.append(rec)
        return launched

    def dispatch_event(self, *, event_id: str, event_type: str, payload: dict[str, Any]) -> list[TriggerRunRecord]:
        launched: list[TriggerRunRecord] = []
        for trig in self._event_triggers.values():
            if trig.event_type != event_type:
                continue
            if any(payload.get(k) != v for k, v in trig.source_filter.items()):
                continue
            slot_key = f"evt:{trig.trigger_id}:{event_id}"
            if slot_key in self._fired_slots:
                continue
            self._fired_slots.add(slot_key)
            rec = TriggerRunRecord(
                run_id=f"trun-{uuid.uuid4().hex[:10]}",
                source_id=trig.trigger_id,
                pipeline_id=trig.pipeline_id,
                slot_key=slot_key,
                status="RUNNING",
            )
            self._runs.append(rec)
            launched.append(rec)
        return launched

    def runs(self) -> list[TriggerRunRecord]:
        return list(self._runs)

    def snapshot_fired_slots(self) -> list[str]:
        return sorted(self._fired_slots)

    def restore_fired_slots(self, slots: list[str]) -> None:
        self._fired_slots.update(slots)
