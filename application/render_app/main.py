from fastapi import FastAPI, Depends

from utils.api.render import (
    RenderTaskSerializer,
    RenderingMaterialResponseSerializer,
    FileRenderingMaterialResponseSerializer,
    InitRenderingTask,
    GetRenderingTasksList,
    GetRenderingTask,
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

from utils.session.session import TokenValiation
from utils.exceptions.response_process_exception import ResponseProcessValiation


app = FastAPI()


# Render Tasks

@app.post(
    "/render/task/",
)
async def init_rendering_task(
    item: RenderTaskSerializer, token: str = Depends(TokenValiation.verify_token_header)
) -> RenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        InitRenderingTask,
        (item,),
    )


@app.get(
    "/render/task/",
)
async def get_rendering_tasks_list(
    token: str = Depends(TokenValiation.verify_token_header)
) -> list[RenderingMaterialResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingTasksList
    )



@app.get(
    "/render/task/{task_id}/",
)
async def get_rendering_task_by_id(
    task_id: int, token: str = Depends(TokenValiation.verify_token_header)
) -> list[RenderingMaterialResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingTask,
        (task_id,),
    )


# Renders


@app.get(
    "/render/",
    dependencies=[
        Depends(
            TokenValiation.verify_token_header
        )
    ]
)
async def get_rendering_materials_list(
    token: str = Depends(TokenValiation.verify_token_header)
) -> list[RenderingMaterialResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingMaterialsList,
    )


@app.get(
    "/render/{render_id}/",
)
async def download_rendering_materials_by_id(
    render_id: int, token: str = Depends(TokenValiation.verify_token_header)
) -> FileRenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingMaterialsById,
        (render_id,),
    )


@app.delete(
    "/render/{render_id}/",
)
async def delete_rendering_materials_by_id(
    render_id: int, token: str = Depends(TokenValiation.verify_token_header)
) -> RenderingMaterialResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DeleteRenderingMaterialsById,
        (render_id,),
    )


# Models


@app.get(
    "/model/",
)
async def get_rendering_model_list(
    token: str = Depends(TokenValiation.verify_token_header)
) -> list[ModelResponseSerializer]:
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingModelsList,
    )


@app.get(
    "/model/{model_id}/",
)
async def download_rendering_model_by_id(
    model_id: int, token: str = Depends(TokenValiation.verify_token_header)
) -> FileModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingModelById,
        (model_id,),
    )


@app.post(
    "/model/",
)
async def upload_rendering_model(
    item: ModelInSerializer, token: str = Depends(TokenValiation.verify_token_header)
) -> ModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        UploadRenderingModel,
        (item,),
    )


@app.put(
    "/model/{model_id}/",
)
async def upload_update_rendering_model_by_id(
    model_id: int, item: ModelInSerializer, token: str = Depends(TokenValiation.verify_token_header)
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
    "/model/{model_id}/",
)
async def delete_rendering_model_by_id(
    model_id: int, token: str = Depends(TokenValiation.verify_token_header)
) -> ModelResponseSerializer:
    return ResponseProcessValiation.invoke(
        token,
        DeleteRenderingModelById,
        (model_id,),
    )
