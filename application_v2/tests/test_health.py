"""Tests for O03: liveness/startup/readiness probes, DB cutoff, migration checks, timeouts, and loop stalls."""

from __future__ import annotations

import time
from dataclasses import dataclass

from fastapi.testclient import TestClient

from xgpu.app import create_app
from xgpu.db import get_engine
from xgpu.events.bus import InMemoryBus
from xgpu.health import (
    CheckResult,
    Criticality,
    DatabaseCheck,
    EventBusCheck,
    HealthService,
    HealthStatus,
    LoopTracker,
    ReconcilerLoopsCheck,
    StorageCheck,
)
from xgpu.storage.base import FakeStorage


class _BrokenBus(InMemoryBus):
    def ping(self) -> None:
        raise ConnectionError("redis unreachable")


class _BrokenStorage(FakeStorage):
    def ping(self) -> None:
        raise ConnectionError("minio unreachable")


@dataclass
class _SlowCheck:
    name: str
    criticality: Criticality
    delay_seconds: float

    def check(self) -> CheckResult:
        time.sleep(self.delay_seconds)
        return CheckResult(name=self.name, status=HealthStatus.OK, criticality=self.criticality, latency_ms=0.0)


def test_healthy_probes_return_200_and_report_db_and_revisions(client: TestClient):
    live = client.get("/health/live")
    assert live.status_code == 200
    assert live.json()["status"] == "OK"

    startup = client.get("/health/startup")
    assert startup.status_code == 200
    assert startup.json()["status"] == "OK"
    assert startup.json()["checks"]["database"]["status"] == "OK"

    ready = client.get("/health/ready")
    assert ready.status_code == 200
    body = ready.json()
    assert body["status"] == "OK"
    assert body["checks"]["database"]["status"] == "OK"
    assert body["checks"]["event_bus"]["status"] == "OK"
    assert body["checks"]["storage"]["status"] == "OK"
    assert body["checks"]["reconcilers"]["status"] == "OK"
    assert body["checks"]["database"]["metadata"]["revisions"]


def test_db_outage_fails_readiness_but_keeps_liveness_up():
    def _dead_engine():
        raise ConnectionError("postgres connection refused")

    health = HealthService(
        checks=[
            DatabaseCheck(_dead_engine),
            EventBusCheck(InMemoryBus()),
            StorageCheck(FakeStorage()),
        ],
        timeout_seconds=1.0,
        startup_ready=lambda: True,
    )
    app = create_app(bus=InMemoryBus(), storage=FakeStorage(), health=health)
    with TestClient(app) as tc:
        # Cutting off DB must flip readiness to 503...
        ready = tc.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["status"] == "FAIL"
        assert ready.json()["checks"]["database"]["status"] == "FAIL"

        # ...without breaking liveness (prevents Kubernetes restart storm).
        live = tc.get("/health/live")
        assert live.status_code == 200
        assert live.json()["status"] == "OK"


def test_migration_revision_mismatch_fails_startup_and_readiness():
    health = HealthService(
        checks=[DatabaseCheck(get_engine, expected_heads_provider=lambda: frozenset({"9999_future"}))],
        timeout_seconds=1.0,
        startup_ready=lambda: True,
    )
    app = create_app(bus=InMemoryBus(), storage=FakeStorage(), health=health)
    with TestClient(app) as tc:
        for path in ("/health/startup", "/health/ready"):
            resp = tc.get(path)
            assert resp.status_code == 503
            assert "schema revision mismatch" in resp.json()["checks"]["database"]["detail"]


def test_optional_dependencies_degrade_readiness_without_503():
    app = create_app(bus=_BrokenBus(), storage=_BrokenStorage())
    with TestClient(app) as tc:
        ready = tc.get("/health/ready")
        assert ready.status_code == 200
        body = ready.json()
        assert body["status"] == "DEGRADED"
        assert body["checks"]["database"]["status"] == "OK"
        assert body["checks"]["event_bus"]["status"] == "DEGRADED"
        assert body["checks"]["storage"]["status"] == "DEGRADED"


def test_slow_dependency_check_respects_timeout():
    health = HealthService(
        checks=[
            _SlowCheck(name="database", criticality=Criticality.CRITICAL, delay_seconds=0.5),
            _SlowCheck(name="event_bus", criticality=Criticality.OPTIONAL, delay_seconds=0.5),
        ],
        timeout_seconds=0.1,
        startup_ready=lambda: True,
    )
    app = create_app(bus=InMemoryBus(), storage=FakeStorage(), health=health)
    with TestClient(app) as tc:
        started = time.perf_counter()
        ready = tc.get("/health/ready")
        elapsed = time.perf_counter() - started
        assert elapsed < 0.45
        assert ready.status_code == 503
        assert ready.json()["checks"]["database"]["status"] == "FAIL"
        assert "timed out" in ready.json()["checks"]["database"]["detail"]
        assert ready.json()["checks"]["event_bus"]["status"] == "DEGRADED"


def test_stalled_scheduler_loop_is_detected_in_readiness_and_prometheus_metrics():
    now = [1000.0]
    tracker = LoopTracker(clock=lambda: now[0], stale_multiplier=5.0)
    tracker.register("scheduler", interval_seconds=2.0, stale_after_seconds=10.0)
    tracker.record_success("scheduler")

    health = HealthService(
        checks=[DatabaseCheck(get_engine), ReconcilerLoopsCheck(tracker)],
        timeout_seconds=1.0,
        startup_ready=lambda: True,
    )
    app = create_app(bus=InMemoryBus(), storage=FakeStorage(), health=health)
    with TestClient(app) as tc:
        assert tc.get("/health/ready").json()["status"] == "OK"

        # Advance synthetic clock beyond staleness window without another success -> scheduler stuck.
        now[0] += 25.0
        ready = tc.get("/health/ready")
        assert ready.status_code == 200
        body = ready.json()
        assert body["status"] == "DEGRADED"
        assert body["checks"]["reconcilers"]["status"] == "DEGRADED"
        assert body["checks"]["reconcilers"]["metadata"]["loops"]["scheduler"]["stalled"] is True

        metrics_text = tc.get("/metrics").text
        assert 'xgpu_loop_healthy{loop="scheduler"} 0.0' in metrics_text
        assert "xgpu_pending_task_groups" in metrics_text
        assert "xgpu_outbox_backlog" in metrics_text
