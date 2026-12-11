from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

router = APIRouter(tags=["observability"])

scheduler_passes = Counter("xgpu_scheduler_passes_total", "Scheduler reconciliation passes")
scheduler_assigned = Counter("xgpu_scheduler_assigned_total", "Attempts assigned by the scheduler")
scheduler_lost = Counter("xgpu_scheduler_lost_total", "Attempts lost because their lease expired")
scheduler_pass_duration = Histogram(
    "xgpu_scheduler_pass_duration_seconds",
    "Wall-clock duration of a single scheduler reconciliation pass",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
queue_wait_seconds = Histogram(
    "xgpu_queue_wait_seconds",
    "Seconds a task group waited in PENDING before assignment (bounded workload_type label only)",
    ["workload_type"],
    buckets=(0.5, 1.0, 5.0, 15.0, 30.0, 60.0, 300.0, 900.0, 3600.0),
)
pending_groups_by_reason = Gauge(
    "xgpu_pending_groups_by_reason",
    "Current PENDING task groups grouped by PendingReason (distinguishing capacity shortage vs policy/system blocks)",
    ["reason"],
)
attempt_retries = Counter(
    "xgpu_attempt_retries_total",
    "Task attempt retries grouped by bounded workload_type and reason",
    ["workload_type", "reason"],
)
inference_ttft_seconds = Histogram(
    "xgpu_inference_ttft_seconds",
    "Inference streaming time-to-first-token (TTFT) in seconds",
    buckets=(0.02, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
inference_request_duration_seconds = Histogram(
    "xgpu_inference_request_duration_seconds",
    "End-to-end inference request completion duration in seconds (non-streaming)",
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)
telemetry_buffer_dropped = Counter(
    "xgpu_telemetry_buffer_dropped_total",
    "Telemetry records dropped due to bounded outage buffer overflow",
    ["stream"],
)
gpu_hardware_alerts = Counter(
    "xgpu_gpu_hardware_alerts_total",
    "GPU hardware health alerts emitted by severity and code",
    ["severity", "code"],
)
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
