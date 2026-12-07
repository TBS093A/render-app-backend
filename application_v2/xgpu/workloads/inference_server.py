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
    endpoint_id: str | None = Field(default=None, description="Set by the platform")


class InferenceServer(AiModelWorkload):
    name = "inference-server"
    params_model = InferenceServerParams
    internal = True
    description = "A replica of an inference endpoint (started by the platform)."
    script = (Path(__file__).parent / "inference_scripts" / "serve.py").read_text()

    def plan(self, params, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={})])]

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: InferenceServerParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        args = {
            "task": params.task.value,
            "model": MODEL_DIR,
            "device": params.device.value,
            "requests": REQUESTS_DIR,
            "responses": RESPONSES_DIR,
        }
        return Assignment(
            image=get_settings().inference_image,
            command=python_command(self.script, args),
            env=dict(OFFLINE_ENV),
            inputs=folder_inputs(
                ctx.storage, stored["_model_prefix"], stored["_model_files"], MODEL_DIR
            ),
            relay={"requests": REQUESTS_DIR, "responses": RESPONSES_DIR},
        )

    def check_spec(self, params, spec: dict, rng) -> dict | None:
        return None

    def finalize(self, db, storage, job) -> dict | None:
        return None


register(InferenceServer())
