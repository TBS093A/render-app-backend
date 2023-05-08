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
)


def map_routers(
    app: FastAPI, 
    modules: list = [
        authentication,
        authorization,
        users
    ]
):
    for module in modules:
        app.include_router(module.router)


app = FastAPI()

map_routers(
    app=app
)

@app.get("/")
async def info():
    return general_settings.to_dict() 
