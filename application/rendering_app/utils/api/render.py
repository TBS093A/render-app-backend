from .abstract_process import AbstractProcess
from pydantic import BaseModel

from utils.db.models_crud import (
    RenderCRUD,
    RenderFileCRUD,
    RenderFileMinioCRUD,
)

from utils.api.jenkins.jenkins_flags_kwargs import (
    BlenderRenderFlags,
)

from utils.api.jenkins.jenkins_scripts_kwargs import (
    BlenderPipelineScriptKwargs,
)

from utils.api.jenkins.jenkins_requests import (
    JenkinsK8SPodCPUPipeline,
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

    def invoke(self, user_id: int, item: RenderTaskSerializer) -> None:
        render_task_flags = BlenderRenderFlags(
            **item.parameters_flags
        )
        render_task_kwargs = BlenderPipelineScriptKwargs(
            **item.parameters_kwargs
        )
        render_task = JenkinsUniversalDistroGPUPipeline().run_pipeline_job(
            software_specified_flags=[render_task_flags],
            pipeline_script_kwargs=[render_task_kwargs],
        )
        return render_task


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
