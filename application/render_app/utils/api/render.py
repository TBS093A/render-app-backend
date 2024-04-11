from .abstract_process import AbstractProcess
from pydantic import BaseModel

from utils.db.models_crud import (
    RenderCRUD,
    RenderFileCRUD,
    RenderFileMinioCRUD,
)

from utils.api.jenkins.jenkins_requests import (
    JenkinsUniversalDistroGPUPipeline,
)

# Serializers


class RenderTaskSerializer(BaseModel):
    model_id: int
    parameters_flags: dict[str, str]
    parameters_kwargs: dict[str, str]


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

    def invoke(self, user_id: int, token: str, item: RenderTaskSerializer) -> None:
        render_task = JenkinsUniversalDistroGPUPipeline().run_pipeline_job(
            user_id = user_id,
            token = token,
            model_id = 0,
            render_id = 0,
            render_name = "default"
        )
        return render_task


class GetRenderingTasksList(AbstractProcess):

    operation_name: str = "Get Rendering Tasks List"

    def invoke(self, user_id: int, token: str) -> None:
        return {
            "render_tasks": [
                {
                    "id": 0,
                    "model_id": 0,
                    "user_id": 0,
                    "name": "",
                    "parameters": {},
                    "status": {
                        "info": "in progress",
                        "percent": 90
                    }
                },
                {
                    "id": 1,
                    "model_id": 0,
                    "user_id": 0,
                    "name": "Material 2",
                    "parameters": {},
                    "status": {
                        "info": "complete"
                    }
                },
            ]
        }


class GetRenderingTask(AbstractProcess):

    operation_name: str = "Get Rendering Task"

    def invoke(self, user_id: int, token: str, task_id: int) -> None:
        return {
            "id": 0,
            "model_id": 0,
            "user_id": 0,
            "name": "",
            "parameters": {},
            "status": {
                "info": "in progress",
                "percent": 90
            }
        }


class GetRenderingMaterialsList(AbstractProcess):

    operation_name: str = "Get Rendering Materials List"

    def invoke(self, user_id: int, token: str) -> str:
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

    def invoke(self, user_id: int, token: str, render_id: int) -> str:
        return {"file": "renders.zip"}


class DeleteRenderingMaterialsById(AbstractProcess):

    operation_name: str = "Delete Rendering Material By Id"

    def invoke(self, user_id: int, token: str, render_id: int) -> str:
        return None
