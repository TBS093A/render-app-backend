from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

router = APIRouter(tags=["observability"])

scheduler_passes = Counter("xgpu_scheduler_passes_total", "Scheduler reconciliation passes")
scheduler_assigned = Counter("xgpu_scheduler_assigned_total", "Attempts assigned by the scheduler")
scheduler_lost = Counter("xgpu_scheduler_lost_total", "Attempts lost because their lease expired")
outbox_published = Counter("xgpu_outbox_published_total", "Events relayed from the outbox to the bus")
background_errors = Counter("xgpu_background_errors_total", "Errors in background loops", ["loop"])
servers_online = Gauge("xgpu_servers_online", "Servers that heartbeated recently")


@router.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
