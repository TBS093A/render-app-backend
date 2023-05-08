# for check more information: https://fastapi.tiangolo.com/tutorial/bigger-applications/

from fastapi import FastAPI
from fastapi.responses import JSONResponse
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

map_routers(
    app=app
)

@app.get("/")
async def info():
    return general_settings.to_dict() 
