from fastapi import FastAPI

from utils.api.render import (
    RenderTaskSerializer,
    RenderingMaterialResponseSerializer,
    FileRenderingMaterialResponseSerializer,
    InitRenderingTask,
    GetRenderingMaterialsList,
    DownloadRenderingMaterialsById,
    DeleteRenderingMaterialsById,
)
from utils.api.model import (
    ModelInSerializer,
    ModelResponseSerializer,
    FileModelResponseSerializer,
    GetRenderingModelsList,
    DownloadRenderingModelById,
    UploadRenderingModel,
    UploadUpdateRenderingModelById,
    DeleteRenderingModelById,
)

from utils.exceptions.response_process_exception import ResponseProcessValiation


app = FastAPI()


# Renders


@app.post(
    "/render/{token}/",
)
async def init_rendering_task(
    token: str, item: RenderTaskSerializer
) -> RenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        InitRenderingTask,
        (item,),
    )


@app.get(
    "/render/{token}/",
)
async def get_renderring_materials_list(
    token: str,
) -> list[RenderingMaterialResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingMaterialsList,
    )


@app.get(
    "/render/{token}/{render_id}/",
)
async def download_rendering_materials_by_id(
    token: str, render_id: int
) -> FileRenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingMaterialsById,
        (render_id,),
    )


@app.get(
    "/render/{token}/{render_id}/",
)
async def delete_rendering_materials_by_id(
    token: str, render_id: int
) -> RenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DeleteRenderingMaterialsById,
        (render_id,),
    )


# Models


@app.get(
    "/model/{token}/",
)
async def get_rendering_model_list(token: str) -> list[ModelResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingModelsList,
    )


@app.get(
    "/model/{token}/{model_id}/",
)
async def download_rendering_model_by_id(
    token: str, model_id: int
) -> FileModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingModelById,
        (model_id,),
    )


@app.post(
    "/model/{token}/",
)
async def upload_rendering_model(
    token: str, item: ModelInSerializer
) -> ModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        UploadRenderingModel,
        (item,),
    )


@app.put(
    "/model/{token}/{model_id}/",
)
async def upload_update_rendering_model_by_id(
    token: str, model_id: int, item: ModelInSerializer
) -> ModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        UploadUpdateRenderingModelById,
        (
            model_id,
            item,
        ),
    )


@app.delete(
    "/model/{token}/{model_id}/",
)
async def delete_rendering_model_by_id(
    token: str, model_id: int
) -> ModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DeleteRenderingModelById,
        (model_id,),
    )
