from .abstract_process import AbstractProcess
from pydantic import BaseModel


# Serializers

class RenderTaskSerializer(BaseModel):
    model_id: int
    parameters: dict[str, str]


class RenderingMaterialSerializer(BaseModel):
    id: int
    model_id: int
    user_id: int
    parameters: dict[str, str]


class RenderingMaterialResponseSerializer(BaseModel):
    status: int
    info: str
    data: RenderingMaterialSerializer


class FileRenderingMaterialSerializer(BaseModel):
    file: str


class FileRenderingMaterialResponseSerializer(BaseModel):
    status: int
    info: str
    data: FileRenderingMaterialSerializer


# API

class InitRenderingTask(AbstractProcess):

    operation_name: str = "Init Rendering Task"

    def invoke(self, item: RenderTaskSerializer) -> None:
        return None


class GetRenderingMaterialsList(AbstractProcess):

    operation_name: str = "Get Rendering Materials List"

    def invoke(self) -> str:
        return {
            "renders": [
                {
                    "id": 0,
                    "model_id": 0,
                    "user_id": 0,
                    "name": "",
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

    def invoke(self, render_id: int) -> str:
        return {"file": "renders.zip"}


class DeleteRenderingMaterialsById(AbstractProcess):

    operation_name: str = "Delete Rendering Material By Id"

    def invoke(self, render_id: int) -> str:
        return None
