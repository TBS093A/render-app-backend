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

from .abstract_consumer import (
    abstract_consumer
)

ws = FastAPI()

ws.add_middleware(
    CORSMiddleware,
    allow_origins=security_cors_settings.allow_origins,
    allow_methods=security_cors_settings.allow_methods,
    allow_headers=security_cors_settings.allow_headers,
)


@ws.websocket("/masters/")
async def master_nodes_metrics(websocket: WebSocket):
    await abstract_consumer.abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.master_nodes_dns
    )

@ws.websocket("/workers/")
async def worker_nodes_metrics(websocket: WebSocket):
    await abstract_consumer.abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.worker_nodes_dns
    )


@ws.websocket("/db-engines/")
async def db_engine_nodes_metrics(websocket: WebSocket):
    await abstract_consumer.abstract_nodes_metrics(
        websocket=websocket,
        nodes_addresses=general_settings.db_engine_nodes_dns
    )

