from .abstract_process import AbstractProcess
from pydantic import BaseModel


# Serializers

class ModelInSerializer(BaseModel):
    name: str
    file: str


class ModelOutSerializer(BaseModel):
    id: int
    user_id: int
    name: str


class ModelResponseSerializer(BaseModel):
    status: int
    info: str
    data: ModelOutSerializer


class FileModelSerializer(BaseModel):
    file: str


class FileModelResponseSerializer(BaseModel):
    status: int
    info: str
    data: FileModelSerializer


# API

class GetRenderingModelsList(AbstractProcess):

    operation_name: str = "Get Rendering Models List"

    def invoke(self) -> str:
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

    def invoke(self, model_id: int) -> str:
        return {"file": "model.blend"}


class UploadRenderingModel(AbstractProcess):

    operation_name: str = "Upload New Rendering Model"

    def invoke(self, item: ModelInSerializer) -> str:
        return None


class UploadUpdateRenderingModelById(AbstractProcess):

    operation_name: str = "Upload Update Rendering Model"

    def invoke(self, model_id: str, item: ModelInSerializer) -> str:
        return None


class DeleteRenderingModelById(AbstractProcess):

    operation_name: str = "Delete Rendering Model"

    def invoke(self, model_id: str) -> str:
        return None


