# use this source for defined uploading files:
# https://fastapi.tiangolo.com/tutorial/request-files/

from typing import Annotated

from fastapi import APIRouter, File, UploadFile

from ..config import (
    pagination_settings
)


router = APIRouter(
    prefix="/models",
    tags=["models"]
    responses={}
)


@router.get("/")
async def get_all_models(
    elements_per_page: int = pagination_settings.elements_per_page
):
    # make gRPC request to DB Engine nodes instances
    return


@router.post("/")
async def create_models(
    model_files: Annotated[
        list[UploadFile],
        File(description="Multiple Models Upload")
    ]
):
    # make gRPC request to DB Engine nodes instances
    return {
        "filenames": [
            file.filename for file in model_files
        ]
    }


@router.get("/{model_id}/")
async def get_single_model(model_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.get("/{model_id}/download/")
async def download_single_model(model_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.delete("/{model_id}/")
async def delete_single_model(model_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.put("/{model_id}/")
async def update_single_model(
    model_id: int,
    model_file: UploadFile
):
    # make gRPC request to DB Engine nodes instances
    return
