"""A replica of an inference endpoint: one long-running task serving requests of an AI model.

Internal: the reconciler starts and cancels these jobs (``xgpu.endpoints``), users create
endpoints instead. The model is downloaded once into /work/in/model; the agent relays requests
into /work/in/requests and answers out of /work/out/responses (``Assignment.relay``), so the
container keeps the sandbox without network. Nothing is uploaded and nothing is verified.
"""

from __future__ import annotations

import enum
from pathlib import Path

from pydantic import Field

from xgpu.config import get_settings
from xgpu.workloads.ai import (
    MODEL_DIR,
    OFFLINE_ENV,
    AiModelParams,
    AiModelWorkload,
    python_command,
)
from xgpu.workloads.base import (
    WORK_IN,
    WORK_OUT,
    Assignment,
    AssignmentContext,
    GroupSpec,
    TaskSpec,
    register,
)
from xgpu.workloads.inputs import folder_inputs
from xgpu.workloads.python_runtime import python_runtime

REQUESTS_DIR = f"{WORK_IN}/requests"
RESPONSES_DIR = f"{WORK_OUT}/responses"


class EndpointTask(str, enum.Enum):
    TEXT_GENERATION = "text-generation"
    EMBEDDINGS = "embeddings"
    CAPTION = "caption"
    OCR = "ocr"
    CLASSIFICATION = "classification"


class InferenceServerParams(AiModelParams):
    task: EndpointTask
    runtime: str = Field(
        default="simple-transformers",
        description="Serving runtime: vllm | sglang | tgi | triton | simple-transformers",
    )
    tensor_parallel_size: int = Field(default=1, ge=1, le=16)
    gpu_memory_utilization: float = Field(default=0.90, gt=0.1, le=0.98)
    endpoint_id: str | None = Field(default=None, description="Set by the platform")
    revision_id: str | None = Field(default=None, description="Set by the platform")


class InferenceServer(AiModelWorkload):
    name = "inference-server"
    params_model = InferenceServerParams
    internal = True
    description = "A replica of an inference endpoint (started by the platform)."
    script = (Path(__file__).parent / "inference_scripts" / "serve.py").read_text()

    def validate(self, db, user, raw_params):
        from xgpu.endpoints.runtimes import get_serving_runtime
        from xgpu.workloads.base import WorkloadError

        params: InferenceServerParams = super().validate(db, user, raw_params)
        try:
            spec = get_serving_runtime(params.runtime)
        except KeyError as exc:
            raise WorkloadError(str(exc), status_code=422) from exc
        if params.tensor_parallel_size > 1 and not spec.supports_tensor_parallel:
            raise WorkloadError(
                f"Runtime {spec.runtime_id!r} does not support tensor_parallel_size={params.tensor_parallel_size}",
                status_code=422,
            )
        if params.tensor_parallel_size > 1 and params.device.value != "CUDA":
            raise WorkloadError("tensor_parallel_size > 1 requires device CUDA", status_code=422)
        return params

    def requirements(self, params: InferenceServerParams):
        from dataclasses import replace

        base = super().requirements(params)
        if params.device.value == "CUDA" and params.tensor_parallel_size > 1:
            return replace(base, gpu_count=params.tensor_parallel_size)
        return base

    def plan(self, params, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={})])]

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        from xgpu.endpoints.runtimes import get_serving_runtime

        params: InferenceServerParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        spec = get_serving_runtime(params.runtime)
        image = (
            get_settings().inference_image
            if params.runtime == "simple-transformers"
            else spec.image_ref
        )
        args = {
            "task": params.task.value,
            "runtime": params.runtime,
            "tensor_parallel_size": params.tensor_parallel_size,
            "gpu_memory_utilization": params.gpu_memory_utilization,
            "model": MODEL_DIR,
            "device": params.device.value,
            "requests": REQUESTS_DIR,
            "responses": RESPONSES_DIR,
        }
        env = dict(OFFLINE_ENV)
        if params.runtime != "simple-transformers":
            env["XGPU_SERVING_RUNTIME"] = params.runtime
        return Assignment(
            image=image,
            command=python_command(self.script, args),
            env=env,
            inputs=folder_inputs(
                ctx.storage, stored["_model_prefix"], stored["_model_files"], MODEL_DIR
            ),
            relay={"requests": REQUESTS_DIR, "responses": RESPONSES_DIR},
            # other runtimes (vllm, tgi, ...) are images of their own
            python=python_runtime(params.python) if params.runtime == "simple-transformers" else None,
        )

    def check_spec(self, params, spec: dict, rng) -> dict | None:
        return None

    def finalize(self, db, storage, job) -> dict | None:
        return None


register(InferenceServer())

