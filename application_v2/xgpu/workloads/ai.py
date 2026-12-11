"""What every workload running an AI model of the catalog shares (batch-inference,
image-generation):

- parameters: the model (``ai_model_id``), the device (CUDA or CPU), the name of the result
  dataset, the minimum GPU memory
- validation: the AI model exists and the user may read it
- inputs: its files (a Hugging Face snapshot folder) frozen at submission and downloaded under
  their own, checked names into /work/in/model
- the container: ``XGPU_INFERENCE_IMAGE`` with the hub offline, running
  ``python -c "ARGS = {...}; <script>"``
- the output: a dataset of the job's owner (``<user>/datasets/<job>/``)
"""

from __future__ import annotations

import enum
import json

from pydantic import BaseModel, Field

from xgpu.authz.policy import AI_MODELS, can_read
from xgpu.catalog.models import AiModel
from xgpu.config import get_settings
from xgpu.workloads.base import (
    WORK_IN,
    WORK_ROOT,
    Assignment,
    AssignmentContext,
    Requirements,
    Workload,
    WorkloadError,
    check_prefix,
    frame_progress,
    upload_outputs,
)
from xgpu.workloads.inputs import folder_files, folder_inputs
from xgpu.workloads.outputs import dataset_prefix
from xgpu.workloads.python_runtime import check_python_version, python_runtime

MODEL_DIR = f"{WORK_IN}/model"
# The agent downloads everything the container needs: nothing may try the network.
OFFLINE_ENV = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}


class AiDevice(str, enum.Enum):
    CUDA = "CUDA"
    CPU = "CPU"


class AiModelParams(BaseModel):
    """Parameters of every AI model workload; each adds its own."""

    ai_model_id: int = Field(description="AI model of the catalog: a Hugging Face snapshot folder")
    name: str | None = Field(default=None, max_length=200, description="Name of the result dataset")
    device: AiDevice = AiDevice.CUDA
    min_gpu_memory_mb: int = Field(default=0, ge=0)
    python: str | None = Field(
        default=None,
        max_length=16,
        description="Python version on a native node (no Docker); a Docker node uses the inference image",
    )


# Run in front of every script: a native agent (no container) has the attempt folder elsewhere
# than /work and says where in XGPU_WORK_ROOT, so container paths inside ARGS are rebased onto it.
_ARGS_PREAMBLE = f"""import json, os
def _xgpu_rebase(value, root=os.environ.get("XGPU_WORK_ROOT") or {WORK_ROOT!r}):
    if isinstance(value, dict):
        return {{key: _xgpu_rebase(item, root) for key, item in value.items()}}
    if isinstance(value, list):
        return [_xgpu_rebase(item, root) for item in value]
    if not isinstance(value, str) or root == {WORK_ROOT!r}:
        return value
    if value == {WORK_ROOT!r}:
        return root
    if value.startswith({WORK_ROOT + "/"!r}):
        return os.path.join(root, *value[{len(WORK_ROOT) + 1}:].split("/"))
    return value
"""


def python_command(script: str, args: dict) -> list[str]:
    """``python -c`` with ``ARGS`` defined in front of ``script`` (paths rebased for native agents)."""
    return [
        "python",
        "-c",
        f"{_ARGS_PREAMBLE}ARGS = _xgpu_rebase(json.loads({json.dumps(args)!r}))\n{script}",
    ]


def command_args(command: list[str]) -> dict:
    """The ARGS a ``python_command`` carries (the inverse, for tests and diagnostics)."""
    import ast

    line = next(x for x in command[2].splitlines() if x.startswith("ARGS = "))
    literal = line.split("json.loads(", 1)[1][: -len("))")]
    return json.loads(ast.literal_eval(literal))


class AiModelWorkload(Workload):
    """Base of the AI model workloads (template method: subclasses plan and build the script args)."""

    params_model = AiModelParams
    script: str  # run in the container after ARGS
    progress_pattern = r"Item:(\d+)"  # the script prints it after each item

    def validate(self, db, user, raw_params):
        params: AiModelParams = super().validate(db, user, raw_params)
        check_python_version(params.python)
        model = db.get(AiModel, params.ai_model_id)
        if model is None:
            raise WorkloadError("AI model not found", status_code=404)
        if not can_read(db, user, model, AI_MODELS):
            raise WorkloadError("Not enough permissions for this AI model", status_code=403)
        return params

    def resolve(self, db, params: AiModelParams, storage) -> dict:
        model = db.get(AiModel, params.ai_model_id)
        return {
            "_model_prefix": model.storage_prefix,
            "_model_files": folder_files(storage, model.storage_prefix, "AI model"),
        }

    def requirements(self, params: AiModelParams) -> Requirements:
        return Requirements(gpu=params.device == AiDevice.CUDA, min_gpu_memory_mb=params.min_gpu_memory_mb)

    @staticmethod
    def output_prefix(job) -> str:
        return dataset_prefix(job)

    def script_args(self, params, stored: dict, start: int, end: int) -> dict:
        """ARGS of the script for items start..end (``model`` and ``device`` are added)."""
        raise NotImplementedError

    def item_inputs(self, ctx: AssignmentContext, start: int, end: int) -> list[dict[str, str]]:
        """Downloads besides the model (e.g. the dataset files of the items)."""
        return []

    def output_sync_dirs(self, params) -> list[str]:
        """Subdirectories under /work/out synced periodically while an attempt runs (e.g. checkpoints)."""
        return []

    def progress(self, start: int, end: int) -> dict:
        """``Assignment.progress``: by default the item being worked on, out of start..end."""
        return frame_progress(self.progress_pattern, start, end)

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: AiModelParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        start, end = ctx.task.spec["start"], ctx.task.spec["end"]
        prefix = check_prefix(ctx.job, ctx.task) if ctx.task.is_check else self.output_prefix(ctx.job)
        args = {"model": MODEL_DIR, "device": params.device.value, **self.script_args(params, stored, start, end)}
        outputs = upload_outputs(ctx.storage, prefix)
        sync_dirs = self.output_sync_dirs(params)
        if sync_dirs and not ctx.task.is_check:
            outputs["sync_dirs"] = list(sync_dirs)
        return Assignment(
            image=get_settings().inference_image,
            command=python_command(self.script, args),
            env=dict(OFFLINE_ENV),
            inputs=folder_inputs(ctx.storage, stored["_model_prefix"], stored["_model_files"], MODEL_DIR)
            + self.item_inputs(ctx, start, end),
            outputs=outputs,
            progress=self.progress(start, end),
            python=python_runtime(params.python),
        )

    def check_spec(self, params, spec: dict, rng) -> dict | None:
        """Verification re-does one random item of the task."""
        index = rng.randint(spec["start"], spec["end"])
        return {"start": index, "end": index}
