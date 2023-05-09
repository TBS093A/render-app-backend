# source: https://github.com/tiangolo/fastapi/issues/98#issuecomment-907452636

from fastapi import FastAPI, WebSocket
from fastapi.middleware.cors import CORSMiddleware

from ..config import (
    general_settings,
    security_cors_settings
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


@ws.websocket("/tasks/")
async def render_tasks_progress(websocket: WebSocket):
    await abstract_consumer.abstract_tasks_progress(
        websocket=websocket
    )

