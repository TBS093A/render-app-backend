from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

router = APIRouter(tags=["observability"])

scheduler_passes = Counter("xgpu_scheduler_passes_total", "Scheduler reconciliation passes")
scheduler_assigned = Counter("xgpu_scheduler_assigned_total", "Attempts assigned by the scheduler")
scheduler_lost = Counter("xgpu_scheduler_lost_total", "Attempts lost because their lease expired")
outbox_published = Counter("xgpu_outbox_published_total", "Events relayed from the outbox to the bus")
background_errors = Counter("xgpu_background_errors_total", "Errors in background loops", ["loop"])
servers_online = Gauge("xgpu_servers_online", "Servers that heartbeated recently")
loop_last_success_timestamp = Gauge(
    "xgpu_loop_last_success_timestamp_seconds",
    "Unix timestamp of the last successful iteration of a background loop",
    ["loop"],
)
loop_healthy = Gauge(
    "xgpu_loop_healthy",
    "1 when the background loop succeeded within its staleness window, 0 when stalled",
    ["loop"],
)
loop_consecutive_errors = Gauge(
    "xgpu_loop_consecutive_errors",
    "Number of consecutive errors in a background loop since its last success",
    ["loop"],
)
pending_task_groups = Gauge("xgpu_pending_task_groups", "Current number of PENDING task groups")
outbox_backlog = Gauge("xgpu_outbox_backlog", "Current number of unpublished outbox events")


@router.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@router.get("/health/live")
async def health_live(request: Request) -> JSONResponse:
    report = await request.app.state.health.liveness()
    return JSONResponse(status_code=report.http_status, content=report.to_dict())


@router.get("/health/startup")
async def health_startup(request: Request) -> JSONResponse:
    report = await request.app.state.health.startup()
    return JSONResponse(status_code=report.http_status, content=report.to_dict())


@router.get("/health/ready")
async def health_ready(request: Request) -> JSONResponse:
    report = await request.app.state.health.readiness()
    return JSONResponse(status_code=report.http_status, content=report.to_dict())
