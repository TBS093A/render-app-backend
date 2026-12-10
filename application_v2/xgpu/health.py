"""Health & readiness port, dependency checks with timeouts, and reconciler loop tracking (O03).

Design:
- Separate liveness (process/event-loop only; never queries external dependencies, preventing DB
  outage restart storms), startup (bootstrap + DB/migration head verified), and readiness (all
  critical dependencies healthy; optional dependencies degrade status without failing readiness).
- Ports & Adapters: :class:`DependencyCheck` strategies and :class:`HealthPort` are pure protocols,
  so tests can inject failing/slow checks and synthetic clocks deterministically.
"""

from __future__ import annotations

import asyncio
import enum
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Protocol

from sqlalchemy import text
from sqlalchemy.engine import Engine

from xgpu.events.bus import EventBus
from xgpu.observability import (
    loop_consecutive_errors,
    loop_healthy,
    loop_last_success_timestamp,
    outbox_backlog,
    pending_task_groups,
)
from xgpu.storage.base import Storage

APP_DIR = Path(__file__).resolve().parent.parent


class HealthStatus(str, enum.Enum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    FAIL = "FAIL"


class Criticality(str, enum.Enum):
    CRITICAL = "CRITICAL"
    OPTIONAL = "OPTIONAL"


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one dependency or reconciler check."""

    name: str
    status: HealthStatus
    criticality: Criticality
    latency_ms: float
    detail: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "status": self.status.value,
            "criticality": self.criticality.value,
            "latency_ms": round(self.latency_ms, 2),
        }
        if self.detail:
            data["detail"] = self.detail
        if self.metadata:
            data["metadata"] = self.metadata
        return data


@dataclass(frozen=True)
class HealthReport:
    """Aggregated probe response."""

    probe: str
    status: HealthStatus
    checks: dict[str, CheckResult] = field(default_factory=dict)

    @property
    def http_status(self) -> int:
        return 503 if self.status == HealthStatus.FAIL else 200

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe": self.probe,
            "status": self.status.value,
            "checks": {name: result.to_dict() for name, result in self.checks.items()},
        }


class DependencyCheck(Protocol):
    name: str
    criticality: Criticality

    def check(self) -> CheckResult: ...


class HealthPort(Protocol):
    async def liveness(self) -> HealthReport: ...

    async def startup(self) -> HealthReport: ...

    async def readiness(self) -> HealthReport: ...


@dataclass
class _LoopState:
    interval_seconds: float
    stale_after_seconds: float
    registered_at: float
    last_success_at: float | None = None
    last_error_at: float | None = None
    last_error: str | None = None
    consecutive_errors: int = 0


class LoopTracker:
    """Thread-safe health tracker for in-process background loops (scheduler, outbox, cleanup)."""

    def __init__(self, clock: Callable[[], float] = time.time, stale_multiplier: float = 5.0) -> None:
        self._clock = clock
        self._stale_multiplier = max(2.0, stale_multiplier)
        self._lock = threading.Lock()
        self._loops: dict[str, _LoopState] = {}

    def register(self, name: str, interval_seconds: float, *, stale_after_seconds: float | None = None) -> None:
        stale = stale_after_seconds if stale_after_seconds is not None else max(30.0, interval_seconds * self._stale_multiplier)
        now = self._clock()
        with self._lock:
            self._loops[name] = _LoopState(
                interval_seconds=interval_seconds,
                stale_after_seconds=stale,
                registered_at=now,
            )
        loop_healthy.labels(loop=name).set(1)
        loop_consecutive_errors.labels(loop=name).set(0)

    def record_success(self, name: str) -> None:
        now = self._clock()
        with self._lock:
            state = self._loops.get(name)
            if state is None:
                return
            state.last_success_at = now
            state.consecutive_errors = 0
            state.last_error = None
        loop_last_success_timestamp.labels(loop=name).set(now)
        loop_healthy.labels(loop=name).set(1)
        loop_consecutive_errors.labels(loop=name).set(0)

    def record_error(self, name: str, error: str) -> None:
        now = self._clock()
        with self._lock:
            state = self._loops.get(name)
            if state is None:
                return
            state.last_error_at = now
            state.last_error = error
            state.consecutive_errors += 1
            errors = state.consecutive_errors
        loop_consecutive_errors.labels(loop=name).set(errors)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = self._clock()
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            items = list(self._loops.items())
        for name, state in items:
            reference = state.last_success_at if state.last_success_at is not None else state.registered_at
            age = max(0.0, now - reference)
            stalled = age > state.stale_after_seconds
            healthy = not stalled
            loop_healthy.labels(loop=name).set(1 if healthy else 0)
            out[name] = {
                "healthy": healthy,
                "stalled": stalled,
                "age_seconds": round(age, 2),
                "stale_after_seconds": state.stale_after_seconds,
                "consecutive_errors": state.consecutive_errors,
                "last_error": state.last_error,
            }
        return out


@lru_cache(maxsize=1)
def expected_alembic_heads() -> frozenset[str]:
    """Read the expected Alembic head revision(s) from the migrations directory."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(APP_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(APP_DIR / "migrations"))
    script = ScriptDirectory.from_config(config)
    return frozenset(script.get_heads())


class DatabaseCheck:
    """Critical check: PostgreSQL round-trip, Alembic head compatibility, and backlog gauges."""

    name = "database"
    criticality = Criticality.CRITICAL

    def __init__(
        self,
        engine_provider: Callable[[], Engine],
        expected_heads_provider: Callable[[], frozenset[str]] = expected_alembic_heads,
    ) -> None:
        self._engine_provider = engine_provider
        self._expected_heads_provider = expected_heads_provider

    def check(self) -> CheckResult:
        started = time.perf_counter()
        try:
            engine = self._engine_provider()
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                revisions = frozenset(
                    row[0] for row in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
                )
                expected = self._expected_heads_provider()
                if expected and revisions != expected:
                    return CheckResult(
                        name=self.name,
                        status=HealthStatus.FAIL,
                        criticality=self.criticality,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        detail=f"schema revision mismatch: current={sorted(revisions)}, expected={sorted(expected)}",
                        metadata={"current_revisions": sorted(revisions), "expected_revisions": sorted(expected)},
                    )
                pending = int(
                    conn.execute(text("SELECT count(*) FROM task_groups WHERE status = 'PENDING'")).scalar() or 0
                )
                unpublished = int(
                    conn.execute(text("SELECT count(*) FROM outbox WHERE published_at IS NULL")).scalar() or 0
                )
            pending_task_groups.set(pending)
            outbox_backlog.set(unpublished)
            return CheckResult(
                name=self.name,
                status=HealthStatus.OK,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                metadata={
                    "revisions": sorted(revisions),
                    "pending_task_groups": pending,
                    "outbox_backlog": unpublished,
                },
            )
        except Exception as exc:
            return CheckResult(
                name=self.name,
                status=HealthStatus.FAIL,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )


class EventBusCheck:
    """Optional check: Redis event bus reachability (outage degrades live WS, not REST API)."""

    name = "event_bus"
    criticality = Criticality.OPTIONAL

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus

    def check(self) -> CheckResult:
        started = time.perf_counter()
        try:
            self._bus.ping()
            return CheckResult(
                name=self.name,
                status=HealthStatus.OK,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                metadata={"backend": type(self._bus).__name__},
            )
        except Exception as exc:
            return CheckResult(
                name=self.name,
                status=HealthStatus.DEGRADED,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
                metadata={"backend": type(self._bus).__name__},
            )


class StorageCheck:
    """Optional check: object storage reachability (outage degrades file transfers, not DB reads)."""

    name = "storage"
    criticality = Criticality.OPTIONAL

    def __init__(self, storage: Storage) -> None:
        self._storage = storage

    def check(self) -> CheckResult:
        started = time.perf_counter()
        try:
            self._storage.ping()
            return CheckResult(
                name=self.name,
                status=HealthStatus.OK,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                metadata={"backend": type(self._storage).__name__},
            )
        except Exception as exc:
            return CheckResult(
                name=self.name,
                status=HealthStatus.DEGRADED,
                criticality=self.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
                metadata={"backend": type(self._storage).__name__},
            )


class ReconcilerLoopsCheck:
    """Optional readiness check reporting background loop liveness and staleness."""

    name = "reconcilers"
    criticality = Criticality.OPTIONAL

    def __init__(self, tracker: LoopTracker) -> None:
        self._tracker = tracker

    def check(self) -> CheckResult:
        started = time.perf_counter()
        snap = self._tracker.snapshot()
        stalled = [name for name, info in snap.items() if info["stalled"]]
        status = HealthStatus.DEGRADED if stalled else HealthStatus.OK
        detail = f"stalled loops: {', '.join(stalled)}" if stalled else None
        return CheckResult(
            name=self.name,
            status=status,
            criticality=self.criticality,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            detail=detail,
            metadata={"loops": snap},
        )


class HealthService:
    """Default implementation of :class:`HealthPort` with bounded per-check timeouts."""

    def __init__(
        self,
        checks: list[DependencyCheck],
        *,
        timeout_seconds: float = 2.0,
        startup_ready: Callable[[], bool] = lambda: True,
    ) -> None:
        self._checks = list(checks)
        self._timeout = max(0.05, timeout_seconds)
        self._startup_ready = startup_ready

    async def _run_check(self, check: DependencyCheck) -> CheckResult:
        started = time.perf_counter()
        try:
            return await asyncio.wait_for(asyncio.to_thread(check.check), timeout=self._timeout)
        except asyncio.TimeoutError:
            status = HealthStatus.FAIL if check.criticality == Criticality.CRITICAL else HealthStatus.DEGRADED
            return CheckResult(
                name=check.name,
                status=status,
                criticality=check.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                detail=f"check timed out after {self._timeout:.2f}s",
            )
        except Exception as exc:
            status = HealthStatus.FAIL if check.criticality == Criticality.CRITICAL else HealthStatus.DEGRADED
            return CheckResult(
                name=check.name,
                status=status,
                criticality=check.criticality,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                detail=f"{type(exc).__name__}: {exc}",
            )

    @staticmethod
    def _aggregate(results: list[CheckResult]) -> HealthStatus:
        if any(r.criticality == Criticality.CRITICAL and r.status == HealthStatus.FAIL for r in results):
            return HealthStatus.FAIL
        if any(r.status != HealthStatus.OK for r in results):
            return HealthStatus.DEGRADED
        return HealthStatus.OK

    async def liveness(self) -> HealthReport:
        # Process/event-loop responsiveness only: external dependency outages must not trigger restarts.
        return HealthReport(probe="live", status=HealthStatus.OK)

    async def startup(self) -> HealthReport:
        if not self._startup_ready():
            return HealthReport(
                probe="startup",
                status=HealthStatus.FAIL,
                checks={
                    "bootstrap": CheckResult(
                        name="bootstrap",
                        status=HealthStatus.FAIL,
                        criticality=Criticality.CRITICAL,
                        latency_ms=0.0,
                        detail="application startup has not completed",
                    )
                },
            )
        critical_checks = [c for c in self._checks if c.criticality == Criticality.CRITICAL]
        results = list(await asyncio.gather(*(self._run_check(c) for c in critical_checks)))
        return HealthReport(
            probe="startup",
            status=self._aggregate(results),
            checks={r.name: r for r in results},
        )

    async def readiness(self) -> HealthReport:
        if not self._startup_ready():
            return await self.startup()
        results = list(await asyncio.gather(*(self._run_check(c) for c in self._checks)))
        return HealthReport(
            probe="ready",
            status=self._aggregate(results),
            checks={r.name: r for r in results},
        )
