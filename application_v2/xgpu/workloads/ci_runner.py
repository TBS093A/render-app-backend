"""A GitHub Actions runner on a GPU node, for one workflow job (GPU tests in CI).

The user registers a just-in-time runner in their repository and submits its config:

    gh api -X POST repos/OWNER/REPO/actions/runners/generate-jitconfig \\
        -f name=xgpu-gpu-1 -F runner_group_id=1 -f 'labels[]=self-hosted' -f 'labels[]=gpu' \\
        --jq .encoded_jit_config

A JIT runner takes exactly one workflow job (``runs-on: [self-hosted, gpu]``) and removes itself,
so the task is never retried (a second attempt could not register again) and the attempt ends with
the workflow job, or after ``timeout_minutes`` when none came.

The config is a credential: it is stored apart from the job's params (``_jit_config``, never in the
API) and reaches only the node running the attempt. The runner image is the operator's
(``XGPU_CI_RUNNER_IMAGE``). Unlike the other workloads it needs the internet (GitHub, packages),
a writable root and its image's own user, so nodes run it only when their agent lists the
``ci-runner`` capability and allows internet access (render-app-scripts: ``XGPU_ALLOW_INTERNET``).
"""

from __future__ import annotations

from pydantic import BaseModel, Field, SecretStr

from xgpu.config import get_settings
from xgpu.workloads.base import (
    Assignment,
    AssignmentContext,
    GroupSpec,
    Requirements,
    TaskSpec,
    Workload,
    register,
)

MAX_JIT_CONFIG_BYTES = 16 * 1024
RUN = 'exec timeout "${XGPU_TIMEOUT_MINUTES}m" /home/runner/run.sh --jitconfig "$XGPU_RUNNER_JITCONFIG"'


class CiRunnerParams(BaseModel):
    jit_config: SecretStr = Field(
        min_length=1,
        max_length=MAX_JIT_CONFIG_BYTES,
        description="encoded_jit_config of POST repos/{owner}/{repo}/actions/runners/generate-jitconfig",
    )
    timeout_minutes: int = Field(
        default=60, ge=1, le=24 * 60, description="Ends a runner that got no job"
    )
    gpu: bool = Field(default=True, description="The workflow job needs a GPU")
    min_gpu_memory_mb: int = Field(default=0, ge=0)


class CiRunner(Workload):
    name = "ci-runner"
    params_model = CiRunnerParams
    description = (
        "A GitHub Actions just-in-time runner on a GPU node: runs one workflow job of your "
        "repository (e.g. GPU tests) and removes itself."
    )

    def resolve(self, db, params: CiRunnerParams, storage) -> dict:
        # the stored params keep only the masked value; this one stays out of the API
        return {"_jit_config": params.jit_config.get_secret_value()}

    def requirements(self, params: CiRunnerParams) -> Requirements:
        return Requirements(gpu=params.gpu, min_gpu_memory_mb=params.min_gpu_memory_mb)

    def plan(self, params: CiRunnerParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={}, max_attempts=1)])]

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: CiRunnerParams = self.parse(ctx.job.params)
        return Assignment(
            image=get_settings().ci_runner_image,
            command=["bash", "-c", RUN],
            env={
                "XGPU_RUNNER_JITCONFIG": ctx.job.params["_jit_config"],
                "XGPU_TIMEOUT_MINUTES": str(params.timeout_minutes),
            },
            network={"mode": "internet"},
        )


register(CiRunner())
