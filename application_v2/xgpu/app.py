"""Application factory: wiring of modules, adapters and background loops."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from xgpu import workloads  # noqa: F401  (registers built-in workload types)
from xgpu.config import Settings, get_settings
from xgpu.db import SessionLocal, get_engine, import_all_models, unit_of_work
from xgpu.events.bus import EventBus, build_bus
from xgpu.events.outbox import relay_outbox
from xgpu.health import (
    DatabaseCheck,
    EventBusCheck,
    HealthPort,
    HealthService,
    LoopTracker,
    ReconcilerLoopsCheck,
    StorageCheck,
)
from xgpu.identity.service import cleanup_expired_tokens, setup_super_admin
from xgpu.observability import (
    background_errors,
    outbox_published,
    scheduler_assigned,
    scheduler_lost,
    scheduler_passes,
)
from xgpu.admission.images import ImageAdmissionMode
from xgpu.plugins.contract import CORE_API_VERSION
from xgpu.security.keys import validate_production_keys
from xgpu.storage.base import FakeStorage, Storage, build_storage

logger = logging.getLogger("xgpu")

APP_DIR = Path(__file__).resolve().parent.parent


def run_migrations() -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(APP_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(APP_DIR / "migrations"))
    command.upgrade(config, "head")


def _scheduler_pass(storage: Storage, telemetry_store=None) -> None:
    from xgpu.scheduling.reconciler import run_once

    report = run_once(storage, telemetry_store=telemetry_store)
    if report.ran:
        scheduler_passes.inc()
        scheduler_assigned.inc(report.assigned)
        scheduler_lost.inc(report.lost)


def _token_cleanup() -> None:
    db = SessionLocal()
    try:
        cleanup_expired_tokens(db)
    finally:
        db.close()


async def _ensure_bucket(storage: Storage, tries: int = 60, delay: float = 2.0) -> None:
    for attempt in range(1, tries + 1):
        try:
            await asyncio.to_thread(storage.ensure_bucket)
            return
        except Exception as exc:
            if attempt == tries:
                logger.exception("Could not ensure the storage bucket exists; create it by hand")
                return
            if attempt == 1:
                logger.warning("Storage not reachable yet (%s); retrying", exc)
            await asyncio.sleep(delay)


async def _loop(name: str, interval: float, fn: Callable[[], object], tracker: LoopTracker | None = None) -> None:
    if tracker is not None:
        tracker.register(name, interval)
    while True:
        try:
            await asyncio.to_thread(fn)
            if tracker is not None:
                tracker.record_success(name)
        except Exception as exc:
            background_errors.labels(loop=name).inc()
            if tracker is not None:
                tracker.record_error(name, f"{type(exc).__name__}: {exc}")
            logger.exception("Background loop %s failed", name)
        await asyncio.sleep(interval)


def create_app(
    settings: Settings | None = None,
    bus: EventBus | None = None,
    storage: Storage | None = None,
    health: HealthPort | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    validate_production_keys(settings)  # fail fast: missing, weak or reused keys in production
    ImageAdmissionMode.parse(settings.image_admission)  # a typo in XGPU_IMAGE_ADMISSION fails startup
    import_all_models()
    loop_tracker = LoopTracker(stale_multiplier=settings.loop_stale_multiplier)
    startup_done = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal startup_done
        if settings.auto_migrate:
            await asyncio.to_thread(run_migrations)
        with unit_of_work() as db:
            setup_super_admin(db)
        startup_done = True
        if isinstance(app.state.storage, FakeStorage) and settings.storage_backend != "fake":
            logger.warning("MINIO_URL is not set: presigned URLs are fake, agents cannot transfer files")
        # Storage may come up after the backend (docker-compose, k8s): keep trying in the background.
        tasks: list[asyncio.Task] = [asyncio.create_task(_ensure_bucket(app.state.storage))]
        if settings.background_loops:
            bus_ = app.state.bus
            storage_ = app.state.storage
            telemetry_store_ = app.state.telemetry_store

            def relay() -> None:
                outbox_published.inc(relay_outbox(bus_))

            def schedule() -> None:
                _scheduler_pass(storage_, telemetry_store_)

            tasks += [
                asyncio.create_task(_loop("scheduler", settings.scheduler_interval_seconds, schedule, loop_tracker)),
                asyncio.create_task(_loop("outbox", 0.5, relay, loop_tracker)),
                asyncio.create_task(
                    _loop("token_cleanup", settings.token_cleanup_interval_seconds, _token_cleanup, loop_tracker)
                ),
            ]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()

    app = FastAPI(title="xgpu", version=CORE_API_VERSION, lifespan=lifespan)
    app.state.settings = settings
    app.state.bus = bus or build_bus(settings.event_bus_backend, settings.redis_url)
    app.state.storage = storage or build_storage(settings)
    from xgpu.secrets.store import build_secret_store
    from xgpu.security.policy_broker import ToolPolicyBroker
    from xgpu.security.sandbox import ExecutorSupervisor
    from xgpu.telemetry.sql_store import build_telemetry_store

    app.state.secret_store = build_secret_store(settings)
    app.state.telemetry_store = build_telemetry_store(settings)
    app.state.policy_broker = ToolPolicyBroker()
    app.state.executor_supervisor = ExecutorSupervisor()
    app.state.loop_tracker = loop_tracker
    app.state.health = health or HealthService(
        checks=[
            DatabaseCheck(get_engine),
            EventBusCheck(app.state.bus),
            StorageCheck(app.state.storage),
            ReconcilerLoopsCheck(loop_tracker),
        ],
        timeout_seconds=settings.health_check_timeout_seconds,
        startup_ready=lambda: startup_done,
    )

    import uuid as _uuid

    from xgpu.audit.context import reset_request_id, set_request_id
    from xgpu.telemetry.tracing import reset_trace_context, set_trace_context, start_trace_from_header

    @app.middleware("http")
    async def request_id_middleware(request, call_next):
        req_id = (request.headers.get("X-Request-Id") or str(_uuid.uuid4()))[:64]
        trace_ctx = start_trace_from_header(request.headers.get("traceparent"))
        token = set_request_id(req_id)
        trace_token = set_trace_context(trace_ctx)
        try:
            response = await call_next(request)
            response.headers["X-Request-Id"] = req_id
            response.headers["traceparent"] = trace_ctx.traceparent
            return response
        finally:
            reset_trace_context(trace_token)
            reset_request_id(token)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from xgpu.admission.api import router as admission_router
    from xgpu.agent.api import router as agent_router
    from xgpu.audit.api import router as audit_router
    from xgpu.billing.api import router as billing_router
    from xgpu.catalog.api import router as catalog_router
    from xgpu.compute.api import router as compute_router
    from xgpu.compute.import_api import router as compute_import_router
    from xgpu.compute.pools_api import router as pools_router
    from xgpu.experiments.api import router as experiments_router
    from xgpu.groups.api import router as groups_router
    from xgpu.identity.api import router as identity_router
    from xgpu.jobs.api import router as jobs_router
    from xgpu.mcp.api import router as mcp_router
    from xgpu.observability import router as observability_router
    from xgpu.pipelines.api import router as pipelines_router
    from xgpu.plugins.api import router as plugins_router
    from xgpu.quotas_policy import router as quotas_router
    from xgpu.secrets.api import router as secrets_router
    from xgpu.sweeps.api import router as sweeps_router
    from xgpu.telemetry.api import router as telemetry_router
    from xgpu.tenancy.api import router as tenancy_router
    from xgpu.endpoints.api import agent_router as endpoints_agent_router
    from xgpu.endpoints.api import router as endpoints_router

    for router in (
        identity_router,
        tenancy_router,
        quotas_router,
        secrets_router,
        audit_router,
        admission_router,
        catalog_router,
        compute_router,
        compute_import_router,
        pools_router,
        groups_router,
        jobs_router,
        experiments_router,
        pipelines_router,
        sweeps_router,
        billing_router,
        endpoints_router,
        agent_router,
        endpoints_agent_router,
        plugins_router,
        mcp_router,
        telemetry_router,
        observability_router,
    ):
        app.include_router(router)
    return app
