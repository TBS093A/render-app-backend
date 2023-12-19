from fastapi import FastAPI

from utils.session.session import Session
from utils.exceptions.response_process_exception import ResponseProcessValiation


app = FastAPI()


class AbstractProcess:

    operation_name: str = ""

    def __init__(self, token: str):
        self.user_metadata: dict[str, str] = Session.get_user_data(token)

    def invoke(self, *args, **kwargs) -> str:
        pass


class InitRenderingTask(AbstractProcess):

    operation_name: str = "Init Rendering Task"

    def invoke(self, model_id: int, **kwargs) -> None:
        return None


class GetRenderingMaterialsList(AbstractProcess):

    operation_name: str = "Get Rendering Materials List"

    def invoke(self, model_id: int, **kwargs) -> str:
        return {
            "renders": [
                {
                    "id": 0,
                    "model_id": 0,
                    "user_id": 0,
                    "name": "Material 1",
                    "parameters": {},
                },
                {
                    "id": 1,
                    "model_id": 0,
                    "user_id": 0,
                    "name": "Material 2",
                    "parameters": {},
                },
            ]
        }


class DownloadRenderingMaterialsById(AbstractProcess):

    operation_name: str = "Download Rendering Materials By Id"

    def invoke(self, render_id: int, **kwargs) -> str:
        return {"file": "renders.zip"}


class DeleteRenderingMaterialsById(AbstractProcess):

    operation_name: str = "Delete Rendering Material By Id"

    def invoke(self, render_id: int) -> str:
        return None


class GetRenderingModelsList(AbstractProcess):

    operation_name: str = "Get Rendering Models List"

    def invoke(self, **kwargs) -> str:
        return {
            "models": [
                {
                    "id": 0,
                    "user_id": 0,
                    "name": "Model 1",
                    "file": "model1.blend",
                },
                {
                    "id": 1,
                    "user_id": 0,
                    "name": "Model 2",
                    "file": "model2.blend",
                },
            ]
        }


class DownloadRenderingModelById(AbstractProcess):

    operation_name: str = "Download Rendering Model By Id"

    def invoke(self, model_id: int, **kwargs) -> str:
        return {"file": "model.blend"}


class UploadRenderingModel(AbstractProcess):

    operation_name: str = "Upload New Rendering Model"

    def invoke(self, model_file: str) -> str:
        return None


class UploadUpdateRenderingModelById(AbstractProcess):

    operation_name: str = "Upload Update Rendering Model"

    def invoke(self, model_id: str, model_file: str) -> str:
        return None


class DeleteRenderingModelById(AbstractProcess):

    operation_name: str = "Delete Rendering Model"

    def invoke(self, model_id: str) -> str:
        return None


@app.post("/render/")
async def root(token: str, model_id: int, **kwargs):
    return ResponseProcessValiation.invoke(
        token,
        InitRenderingTask,
        (model_id,),
        **kwargs,
    )


@app.get("/render/")
async def root(token: str):
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingMaterialsList,
    )


@app.get("/render/{render_id}/")
async def root(token: str, render_id: int):
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingMaterialsById,
        (render_id,),
    )


@app.get("/model/")
async def root(token: str):
    return ResponseProcessValiation.invoke(
        token,
        GetRenderingModelsList,
    )


@app.get("/model/{model_id}/")
async def root(token: str, model_id: int):
    return ResponseProcessValiation.invoke(
        token,
        DownloadRenderingModelById,
        (model_id,),
    )


@app.post("/model/")
async def root(token: str, model_file: str):
    return ResponseProcessValiation.invoke(
        token,
        UploadRenderingModel,
        (model_file,),
    )


@app.put("/model/{model_id}/")
async def root(token: str, model_id: int, model_file: str):
    return ResponseProcessValiation.invoke(
        token,
        UploadUpdateRenderingModelById,
        (model_file,),
    )


@app.delete("/model/{model_id}/")
async def root(token: str, model_id: id):
    return ResponseProcessValiation.invoke(
        token,
        DeleteRenderingModelById,
        (model_id,),
    )
