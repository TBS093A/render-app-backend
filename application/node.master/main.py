# for check more information: https://fastapi.tiangolo.com/tutorial/bigger-applications/

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from .config import (
    general_settings,
    security_auth_settings
)

from .routers import (
    authentication,
    authorization,
    users,
    models,
    renders
)

from .websockets import (
    metrics,
    tasks_rendering
)


def map_routers(
    app: FastAPI, 
    modules: list = [
        authentication,
        authorization,
        users,
        models,
        renders
    ]
):
    for module in modules:
        app.include_router(module.router)

def map_websockets(
    app: FastAPI,
    websockets: dict = {
       "/ws/nodes/metrics": metrics.ws,
       "/ws/render/tasks": tasks_rendering.ws 
    }
):
    for path, websocket in websockets.items():
        app.mount(
            endpoint, websocket
        )


app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=security_cors_settings.allow_origins,
    allow_methods=security_cors_settings.allow_methods,
    allow_headers=security_cors_settings.allow_headers,
)

map_routers(
    app=app
)

@app.get("/")
async def info():
    return general_settings.to_dict() 
