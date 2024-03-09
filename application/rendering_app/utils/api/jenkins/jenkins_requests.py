import requests
import json

from utils.env_singleton import EnvSingleton

from .jenkins_flags_objects import (
    AbstractFlags,
    BlenderLogsFlags,
    BlenderPythonFlags,
    BlenderRenderFlags,
    BlenderAnimationPlaybackFlags,
    BlenderFormatFlags,
)

from .jenkins_scripts_kwargs import (
    AbstractKwargs,
)

from fastapi import status
from utils.exceptions.exceptions import (
    RenderingException
)


class AbstractJenkinsAPI:

    def __init__(self):
        self.url = EnvSingleton.jenkins_url

    def run_pipeline_job(self) -> requests.Response:
        pass

    def prepare_payload(
        self,
        flags_objects: list[AbstractFlags],
        kwargs_objects: list[AbstractKwargs],
    ) -> dict:
        software = ""
        flags_dict = ""
        for flag_object in flags_objects:
            flags_dict += flag_object.get_flag()
            if software == "":
                software = flag_object.software
            if software != "":
                if software != flag_object.software:
                    raise RenderingException(
                        status_code = status.HTTP_500_INTERNAL_SERVER_ERROR,
                        type = "Invalid Sofware Definition (Software Flags)",
                        error = Exception(
                            "You can't mix flags from different software in one pipeline!"
                        )
                    )
        kwargs_dict = {}
        for kwargs_object in kwargs_objects:
            kwargs_dict = dict(kwargs_dict, **kwargs_object.to_dict())
            if software == "":
                software = kwargs_object.software
            if software != "":
                if software != kwargs_object.software:
                    raise RenderingException(
                        status_code = status.HTTP_500_INTERNAL_SERVER_ERROR,
                        type = "Invalid Sofware Definition (Script Kwargs)",
                        error = Exception(
                            "You can't mix flags from different software in one pipeline!"
                        )
                    )
        return dict(
            {
                "SOFTWARE": software,
                "SOFTWARE_FLAGS": flags_dict,
            },
            **kwargs_dict,
        )

    def init_pipeline_job(
        self, pipeline_user, pipeline_token: str, payload: dict
    ) -> requests.Response:
        request = requests.post(
            f"{ self.url }/generic-webhook-trigger/invoke",
            data=json.dumps(payload),
            headers={"Content-Type": "application/json", "token": token},
            auth=(pipeline_user, pipeline_token),
        )
        return request


class JenkinsK8SPodCPUPipeline(AbstractJenkinsAPI):

    def __init__(self):
        super().__init__()
        self.user = EnvSingleton.jenkins_user
        self.token = EnvSingleton.jenkins_k8s_pod_cpu_pipeline_token

    def run_pipeline_job(
        self,
        software_specified_flags: list[AbstractFlags],
        pipeline_script_kwargs: list[AbstractKwargs],
    ) -> requests.Response:
        """
        k8s pipeline job (Blender CPU)

        :param software_specified_flags: list of flags objects, which defines values for particular software (for e.g. `blender` -> `blender --help`)
        :param pipeline_script_kwargs: list of kwargs objects, which defines values for python script which is used / injected inside invoked pipeline -> see `render-app-blender-scripts` repo or `cloud.config` repo -> `jenkins` -> `scripts` -> `backend` -> `blender` -> `Jenkinsfile` -> line 273
        """
        return self.init_pipeline_job(
            pipeline_user=self.user,
            pipeline_token=self.token,
            payload=self.prepare_payload(
                flags_objects=software_specified_flags,
                kwargs_objects=pipeline_script_kwargs,
            ),
        )


class JenkinsUniversalDistroGPUPipeline(AbstractJenkinsAPI):

    def __init__(self):
        super().__init__()
        self.user = EnvSingleton.jenkins_user
        self.token = EnvSingleton.jenkins_universal_distro_gpu_pipeline_token

    def run_pipeline_job(
        self,
        software_specified_flags: list[AbstractFlags],
        pipeline_script_kwargs: list[AbstractKwargs],
    ) -> requests.Response:
        """
        Universal Distro pipeline job (Blender GPU)

        :param software_specified_flags: list of flags objects, which defines values for particular software (for e.g. `blender` -> `blender --help`)
        :param pipeline_script_kwargs: list of kwargs objects, which defines values for python script which is used / injected inside invoked pipeline -> see `render-app-blender-scripts` repo or `cloud.config` repo -> `jenkins` -> `scripts` -> `backend` -> `blender` -> `Jenkinsfile` -> line 273
        """
         return self.init_pipeline_job(
            pipeline_user=self.user,
            pipeline_token=self.token,
            payload=self.prepare_payload(
                flags_objects=software_specified_flags,
                kwargs_objects=pipeline_script_kwargs,
            ),
        )

