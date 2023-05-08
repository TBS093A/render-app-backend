# source: https://github.com/tiangolo/fastapi/issues/98#issuecomment-907452636

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from ..config import (
    general_settings,
    security_cors_settings
)

from ..functionality.utils.metrics import (
    MetricsUtils
)


ws = FastAPI()

ws.add_middleware(
    CORSMiddleware,
    allow_origins=security_cors_settings.allow_origins,
    allow_methods=security_cors_settings.allow_methods,
    allow_headers=security_cors_settings.allow_headers,
)

async def abstract_nodes_metrics(
    websocket: Websocket,
    nodes_addresses: list[str]
):
    await websocket.accept()

    nodes_metrics = MetricsUtils(
        nodes_addresses=nodes_addresses
    )

    metrics_json = {}

    while True:
        metrics_json = {}
        await for node_metrics in nodes_metrics.get_nodes_metrics_via_websocket(self):
            metrics_json = {
                **node_metrics
            }
        await websocket.send_text(
            f"{ metrics_json }"
        )


@ws.websocket("/ws/nodes/metrics/masters")
async def master_nodes_metrics(websocket: WebSocket):
    await abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.master_nodes_dns
    )

@ws.websocket("/ws/nodes/metrics/workers")
async def worker_nodes_metrics(websocket: WebSocket):
    await abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.worker_nodes_dns
    )


@ws.websocket("/ws/nodes/metrics/db-engines")
async def db_engine_nodes_metrics(websocket: WebSocket):
    await abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.db_engine_nodes_dns
    )

