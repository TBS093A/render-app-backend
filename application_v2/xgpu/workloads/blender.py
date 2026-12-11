"""What every Blender workload shares: a .blend scene of the user's 3D catalog, rendered with the
stock Blender CLI in ``XGPU_BLENDER_IMAGE``.

- parameters: the scene (``model_id``) and the render settings (engine, device, resolution,
  samples, minimum GPU memory)
- validation: the model exists, the user may read it, it is a .blend file
- inputs: the scene's storage key is frozen at submission and downloaded as /work/in/scene.blend
- the command: ``blender -b scene.blend [--python-expr <settings + script>] <args> -- --cycles-device X``
"""

from __future__ import annotations

import enum

from pydantic import BaseModel, Field

from xgpu.catalog.models import ThreeDModel
from xgpu.config import get_settings
from xgpu.workloads.base import WORK_IN, Requirements, Workload
from xgpu.workloads.inputs import readable_model

SCENE_PATH = f"{WORK_IN}/scene.blend"
BLEND = frozenset({"blend"})


class RenderEngine(str, enum.Enum):
    CYCLES = "CYCLES"
    BLENDER_EEVEE = "BLENDER_EEVEE"
    BLENDER_EEVEE_NEXT = "BLENDER_EEVEE_NEXT"

    @property
    def blender_cli_name(self) -> str:
        # Blender 4.2+ renamed BLENDER_EEVEE -> BLENDER_EEVEE_NEXT; accept both in API, emit 4.2-valid engine name.
        if self == RenderEngine.BLENDER_EEVEE:
            return RenderEngine.BLENDER_EEVEE_NEXT.value
        return self.value


class RenderDevice(str, enum.Enum):
    OPTIX = "OPTIX"
    CUDA = "CUDA"
    HIP = "HIP"
    CPU = "CPU"


class BlenderSceneParams(BaseModel):
    """Parameters of every Blender workload; each adds its own."""

    model_id: int
    name: str | None = Field(default=None, max_length=200)
    engine: RenderEngine = RenderEngine.CYCLES
    device: RenderDevice = RenderDevice.OPTIX
    resolution_x: int | None = Field(default=None, ge=16, le=16_384)
    resolution_y: int | None = Field(default=None, ge=16, le=16_384)
    samples: int | None = Field(default=None, ge=1, le=100_000)
    min_gpu_memory_mb: int = Field(default=0, ge=0)

    model_config = {"protected_namespaces": ()}


def scene_settings(params: BlenderSceneParams) -> list[str]:
    """Python lines applying the render settings to ``s`` (the scene); empty when none are set."""
    lines = []
    if params.resolution_x:
        lines.append(f"s.render.resolution_x = {params.resolution_x}")
    if params.resolution_y:
        lines.append(f"s.render.resolution_y = {params.resolution_y}")
    if params.resolution_x or params.resolution_y:
        lines.append("s.render.resolution_percentage = 100")
    if params.samples and params.engine == RenderEngine.CYCLES:
        lines.append(f"s.cycles.samples = {params.samples}")
    return lines


def blender_command(params: BlenderSceneParams, python: str | None, args: list[str]) -> list[str]:
    """``blender -b <scene> -E <engine> [--python-expr python] <args>`` plus Cycles device.

    Blender evaluates CLI arguments strictly left-to-right, so ``-E <engine>`` MUST precede
    ``--python-expr`` (which may invoke ``bpy.ops.render.render()``) and render flags (``-a``).
    """
    command = ["blender", "-b", SCENE_PATH, "-E", params.engine.blender_cli_name]
    if python:
        command += ["--python-expr", python]
    command += [*args]
    if params.engine == RenderEngine.CYCLES:
        command += ["--", "--cycles-device", params.device.value]
    return command


class BlenderWorkload(Workload):
    """Base of the Blender workloads (template method: subclasses plan and build the command)."""

    params_model = BlenderSceneParams

    def validate(self, db, user, raw_params):
        params: BlenderSceneParams = super().validate(db, user, raw_params)
        readable_model(db, user, params.model_id, BLEND, self.name)
        return params

    def resolve(self, db, params: BlenderSceneParams, storage) -> dict:
        model = db.query(ThreeDModel).filter(ThreeDModel.id == params.model_id).first()
        return {"_model_path": model.path}

    def requirements(self, params: BlenderSceneParams) -> Requirements:
        return Requirements(gpu=params.device != RenderDevice.CPU, min_gpu_memory_mb=params.min_gpu_memory_mb)

    @staticmethod
    def image() -> str:
        return get_settings().blender_image

    @staticmethod
    def scene_input(ctx) -> list[dict[str, str]]:
        """The frozen scene, downloaded where ``blender_command`` opens it."""
        return [{"url": ctx.storage.presign_get(ctx.job.params["_model_path"]), "path": SCENE_PATH}]
