# use this source for defined uploading files:
# https://fastapi.tiangolo.com/tutorial/request-files/

from typing import Annotated

from fastapi import APIRouter, File, UploadFile

from ..config import (
    pagination_settings
)


router = APIRouter(
    prefix="/renders",
    tags=["renders"]
    responses={}
)


@router.get("/")
async def get_all_ready_renders(
    elements_per_page: int = pagination_settings.elements_per_page
):
    # make gRPC request to DB Engine nodes instances
    return


@router.post("/tasks/")
async def create_rendering_task(
    parameters: dict
):
    # make gRPC request to Worker nodes instances
    # check performance of all workers before do that
    return 


@router.get("/tasks/")
async def get_all_rendering_tasks(
    elements_per_page: int = pagination_settings.elements_per_page
):
    # make gRPC request to DB Engine nodes instances
    return


@router.get("/{render_id}/")
async def get_single_render(render_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.get("/{render_id}/download/")
async def download_single_render(render_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.delete("/{render_id}/")
async def delete_single_render(render_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.put("/{render_id}/")
async def update_single_render(
    render_id: int,
    parameters: dict
):
    # make gRPC request to Worker nodes instances
    return
