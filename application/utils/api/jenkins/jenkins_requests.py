import requests
import json

from utils.env_singleton import EnvSingleton

from fastapi import status
from utils.exceptions.exceptions import (
    RenderingException,
    JenkinsException
)


class AbstractJenkinsAPI:

    def __init__(self):
        self.url = EnvSingleton.jenkins_url

    def run_pipeline_job(self) -> requests.Response:
        pass

    def init_pipeline_job(
        self, pipeline_user, pipeline_token: str, payload: dict
    ) -> requests.Response:
        request = requests.post(
            f"{ self.url }/generic-webhook-trigger/invoke",
            data=json.dumps(payload),
            headers={"Content-Type": "application/json", "token": pipeline_token},
            auth=(pipeline_user, pipeline_token),
        )
        if "Error" in request.text:
            raise JenkinsException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                type="Jenkins Connection Error",
                error=request.text
            )
        return request.text


class JenkinsUniversalDistroGPUPipeline(AbstractJenkinsAPI):

    def __init__(self):
        super().__init__()
        self.jenkins_pipeline_user = EnvSingleton.jenkins_user
        self.jenkins_pipeline_token = EnvSingleton.jenkins_universal_distro_gpu_pipeline_token

    def run_pipeline_job(
        self,
        user_id: int,
        token: str,
        model_id: int,
        render_id: int,
        render_name: str,
        scripts_data_source_branch: str = "develop",
        frame_start: int = None,
        frame_end: int = None
    ) -> requests.Response:
        """
        Universal Distro pipeline job (Blender GPU)
        """

        payload = {
            "USER_ID": user_id,
            "USER_AUTH_TOKEN": token,
            "MODEL_ID": model_id,
            "RENDER_ID": render_id,
            "RENDER_NAME": render_name,
            "SCRIPTS_DATA_SOURCE_BRANCH": scripts_data_source_branch,
        }

        if frame_start != None:

            payload["FRAME_START"] = frame_start

        if frame_start != None and frame_end != None:

            payload["FRAME_START"] = frame_start
            payload["FRAME_END"] = frame_end

        if frame_start == None and frame_end != None:

            payload["FRAME_START"] = 0
            payload["FRAME_END"] = frame_end

        return self.init_pipeline_job(
            pipeline_user=self.jenkins_pipeline_user,
            pipeline_token=self.jenkins_pipeline_token,
            payload=payload
        )

