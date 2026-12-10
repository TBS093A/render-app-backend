"""Inference Replica Lifecycle, Health Probe Channel, Graceful Draining & Endpoint SLOs (Stage S1: I04).

Design invariants (per I04):
- Explicit ``ReplicaLifecycleState`` state machine: ``STARTING`` -> ``LOADING`` -> ``READY`` ->
  ``DRAINING`` / ``FAILED``. Readiness is driven by structured agent health probe reports, NEVER
  by scraping stdout logs.
- Requests are routed strictly to ``READY`` replicas: a replica in ``STARTING``, ``LOADING``,
  ``DRAINING``, or ``FAILED`` NEVER receives new traffic.
- A model that fails warmup/readiness transitions to ``FAILED`` with an explicit, structured
  ``readiness_error`` reason.
- Downscale transitions excess replicas to ``DRAINING`` and preserves active in-flight generations
  until ``active_requests == 0`` or the configured ``drain_grace_seconds`` expires.
- Autoscaling considers both inflight backlog and p95 latency SLOs; TTFT is observed directly in
  ``xgpu.observability.inference_ttft_seconds``.
"""

from __future__ import annotations

import enum
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from xgpu.observability import inference_ttft_seconds


class ReplicaLifecycleState(str, enum.Enum):
    STARTING = "STARTING"
    LOADING = "LOADING"
    READY = "READY"
    DRAINING = "DRAINING"
    FAILED = "FAILED"


_VALID_TRANSITIONS: dict[ReplicaLifecycleState, frozenset[ReplicaLifecycleState]] = {
    ReplicaLifecycleState.STARTING: frozenset(
        {ReplicaLifecycleState.LOADING, ReplicaLifecycleState.FAILED, ReplicaLifecycleState.DRAINING}
    ),
    ReplicaLifecycleState.LOADING: frozenset(
        {ReplicaLifecycleState.READY, ReplicaLifecycleState.FAILED, ReplicaLifecycleState.DRAINING}
    ),
    ReplicaLifecycleState.READY: frozenset(
        {ReplicaLifecycleState.DRAINING, ReplicaLifecycleState.FAILED}
    ),
    ReplicaLifecycleState.DRAINING: frozenset({ReplicaLifecycleState.FAILED}),
    ReplicaLifecycleState.FAILED: frozenset(),
}


class InvalidLifecycleTransitionError(ValueError):
    """Raised when a replica attempts an illegal lifecycle transition."""


@dataclass
class ReplicaHealthRecord:
    """Structured health & lifecycle state reported over the agent health channel (I04)."""

    replica_id: str
    endpoint_id: str
    state: ReplicaLifecycleState = ReplicaLifecycleState.STARTING
    warmup_completed: bool = False
    active_requests: int = 0
    readiness_error: str | None = None
    last_probe_at: datetime | None = None
    drain_started_at: datetime | None = None
    drain_grace_seconds: int = 60
    started_at: datetime = field(default_factory=datetime.utcnow)

    def transition_to(self, target: ReplicaLifecycleState, *, now: datetime, error: str | None = None) -> None:
        if target == self.state:
            self.last_probe_at = now
            return
        allowed = _VALID_TRANSITIONS.get(self.state, frozenset())
        if target not in allowed:
            raise InvalidLifecycleTransitionError(
                f"Replica {self.replica_id!r} cannot transition {self.state.value} -> {target.value}"
            )
        self.state = target
        self.last_probe_at = now
        if target == ReplicaLifecycleState.FAILED:
            self.readiness_error = error or "model readiness probe failed"
        elif target == ReplicaLifecycleState.DRAINING:
            self.drain_started_at = now

    @property
    def is_routable(self) -> bool:
        """Only READY replicas with completed warmup may receive new traffic."""
        return self.state == ReplicaLifecycleState.READY and self.warmup_completed

    def can_terminate(self, now: datetime) -> bool:
        """During DRAINING, preserve active generations until finished or grace period expires."""
        if self.state == ReplicaLifecycleState.FAILED:
            return True
        if self.state != ReplicaLifecycleState.DRAINING:
            return False
        if self.active_requests <= 0:
            return True
        if self.drain_started_at is None:
            return False
        return (now - self.drain_started_at) >= timedelta(seconds=self.drain_grace_seconds)

    def to_dict(self) -> dict[str, Any]:
        return {
            "replica_id": self.replica_id,
            "endpoint_id": self.endpoint_id,
            "state": self.state.value,
            "warmup_completed": self.warmup_completed,
            "active_requests": self.active_requests,
            "readiness_error": self.readiness_error,
            "is_routable": self.is_routable,
            "last_probe_at": self.last_probe_at.isoformat() if self.last_probe_at else None,
            "drain_started_at": self.drain_started_at.isoformat() if self.drain_started_at else None,
            "drain_grace_seconds": self.drain_grace_seconds,
        }


class ReplicaLifecycleManager:
    """Manages structured health probes, READY-only routing, and graceful draining (I04)."""

    def __init__(self, *, readiness_timeout_seconds: int = 300) -> None:
        self.readiness_timeout_seconds = readiness_timeout_seconds
        self._replicas: dict[str, ReplicaHealthRecord] = {}

    def register_replica(
        self,
        *,
        replica_id: str,
        endpoint_id: str,
        now: datetime | None = None,
        drain_grace_seconds: int = 60,
    ) -> ReplicaHealthRecord:
        ts = now or datetime.utcnow()
        rec = ReplicaHealthRecord(
            replica_id=replica_id,
            endpoint_id=endpoint_id,
            state=ReplicaLifecycleState.STARTING,
            started_at=ts,
            last_probe_at=ts,
            drain_grace_seconds=drain_grace_seconds,
        )
        self._replicas[replica_id] = rec
        return rec

    def report_health_probe(
        self,
        *,
        replica_id: str,
        state: ReplicaLifecycleState,
        warmup_completed: bool = False,
        error: str | None = None,
        now: datetime | None = None,
    ) -> ReplicaHealthRecord:
        ts = now or datetime.utcnow()
        rec = self._require(replica_id)
        if state == ReplicaLifecycleState.READY and not warmup_completed:
            raise ValueError("Replica cannot enter READY before warmup_completed=True")
        rec.warmup_completed = warmup_completed or rec.warmup_completed
        rec.transition_to(state, now=ts, error=error)
        return rec

    def enforce_readiness_timeouts(self, now: datetime) -> list[ReplicaHealthRecord]:
        """Fail STARTING/LOADING replicas that exceeded readiness_timeout_seconds with a clear error."""
        timed_out: list[ReplicaHealthRecord] = []
        limit = timedelta(seconds=self.readiness_timeout_seconds)
        for rec in self._replicas.values():
            if rec.state in (ReplicaLifecycleState.STARTING, ReplicaLifecycleState.LOADING):
                if (now - rec.started_at) >= limit:
                    rec.transition_to(
                        ReplicaLifecycleState.FAILED,
                        now=now,
                        error=f"model failed to reach READY within {self.readiness_timeout_seconds}s readiness timeout",
                    )
                    timed_out.append(rec)
        return timed_out

    def select_routable_replica(self, endpoint_id: str) -> ReplicaHealthRecord | None:
        """Select least-loaded READY replica; NEVER routes to STARTING, LOADING, DRAINING, or FAILED."""
        routable = [
            rec
            for rec in self._replicas.values()
            if rec.endpoint_id == endpoint_id and rec.is_routable
        ]
        if not routable:
            return None
        routable.sort(key=lambda r: (r.active_requests, r.replica_id))
        return routable[0]

    def begin_request(self, replica_id: str) -> ReplicaHealthRecord:
        rec = self._require(replica_id)
        if not rec.is_routable:
            raise RuntimeError(f"Cannot dispatch request to replica {replica_id!r} in state {rec.state.value}")
        rec.active_requests += 1
        return rec

    def finish_request(self, replica_id: str) -> ReplicaHealthRecord:
        rec = self._require(replica_id)
        rec.active_requests = max(0, rec.active_requests - 1)
        return rec

    def begin_drain(
        self,
        *,
        replica_id: str,
        now: datetime | None = None,
        grace_seconds: int | None = None,
    ) -> ReplicaHealthRecord:
        ts = now or datetime.utcnow()
        rec = self._require(replica_id)
        if grace_seconds is not None:
            rec.drain_grace_seconds = grace_seconds
        rec.transition_to(ReplicaLifecycleState.DRAINING, now=ts)
        return rec

    def get(self, replica_id: str) -> ReplicaHealthRecord:
        return self._require(replica_id)

    def endpoint_replicas(self, endpoint_id: str) -> list[ReplicaHealthRecord]:
        return [r for r in self._replicas.values() if r.endpoint_id == endpoint_id]

    def _require(self, replica_id: str) -> ReplicaHealthRecord:
        rec = self._replicas.get(replica_id)
        if rec is None:
            raise KeyError(f"Unknown replica {replica_id!r}")
        return rec


@dataclass(frozen=True)
class EndpointSloSnapshot:
    endpoint_id: str
    sample_count: int
    error_count: int
    error_rate: float
    ttft_p50_ms: float
    ttft_p95_ms: float
    latency_p95_ms: float


class EndpointSloTracker:
    """Tracks bounded rolling TTFT, p95 latency, and error rate per endpoint and recommends scaling (I04)."""

    def __init__(self, *, window_size: int = 500) -> None:
        self.window_size = window_size
        self._ttft_ms: dict[str, deque[float]] = {}
        self._latency_ms: dict[str, deque[float]] = {}
        self._errors: dict[str, deque[int]] = {}

    def record(
        self,
        *,
        endpoint_id: str,
        ttft_ms: float | None,
        total_latency_ms: float,
        failed: bool = False,
    ) -> None:
        lat_q = self._latency_ms.setdefault(endpoint_id, deque(maxlen=self.window_size))
        err_q = self._errors.setdefault(endpoint_id, deque(maxlen=self.window_size))
        lat_q.append(max(0.0, float(total_latency_ms)))
        err_q.append(1 if failed else 0)
        if ttft_ms is not None and ttft_ms >= 0:
            ttft_q = self._ttft_ms.setdefault(endpoint_id, deque(maxlen=self.window_size))
            ttft_q.append(float(ttft_ms))
            inference_ttft_seconds.observe(float(ttft_ms) / 1000.0)

    @staticmethod
    def _percentile(values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
        return ordered[idx]

    def snapshot(self, endpoint_id: str) -> EndpointSloSnapshot:
        lat = list(self._latency_ms.get(endpoint_id, ()))
        ttft = list(self._ttft_ms.get(endpoint_id, ()))
        errs = list(self._errors.get(endpoint_id, ()))
        count = len(lat)
        err_count = sum(errs)
        return EndpointSloSnapshot(
            endpoint_id=endpoint_id,
            sample_count=count,
            error_count=err_count,
            error_rate=(err_count / count) if count else 0.0,
            ttft_p50_ms=self._percentile(ttft, 50.0),
            ttft_p95_ms=self._percentile(ttft, 95.0),
            latency_p95_ms=self._percentile(lat, 95.0),
        )

    def recommend_replicas(
        self,
        *,
        endpoint_id: str,
        current_ready: int,
        inflight_requests: int,
        min_replicas: int,
        max_replicas: int,
        target_inflight_per_replica: int = 8,
        target_p95_ms: float = 1500.0,
    ) -> int:
        """Autoscaling decision driven by inflight concurrency AND p95 latency SLO (I04)."""
        by_inflight = math.ceil(inflight_requests / max(1, target_inflight_per_replica)) if inflight_requests > 0 else 0
        snap = self.snapshot(endpoint_id)
        by_latency = current_ready
        if snap.sample_count >= 5 and snap.latency_p95_ms > target_p95_ms:
            ratio = snap.latency_p95_ms / max(1.0, target_p95_ms)
            by_latency = max(current_ready + 1, math.ceil(max(1, current_ready) * ratio))
        desired = max(min_replicas, by_inflight, by_latency)
        return min(max_replicas, desired)
