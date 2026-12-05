"""Blender render farm workload: a frame range split into independent chunks.

Each chunk is a task group of size 1 running the stock Blender CLI in a container:

    blender -b /work/in/scene.blend --python-expr <settings> -o /work/out/frame_#### -F PNG
            -E CYCLES -s <start> -e <end> -a -- --cycles-device OPTIX
"""

from __future__ import annotations

import enum

from pydantic import BaseModel, Field, model_validator

from xgpu.authz.policy import THREE_D_MODELS, can_read
from xgpu.catalog.models import ThreeDModel, ThreeDRender
from xgpu.config import get_settings
from xgpu.workloads.base import (
    WORK_IN,
    WORK_OUT,
    Assignment,
    AssignmentContext,
    GroupSpec,
    Requirements,
    TaskSpec,
    Workload,
    WorkloadError,
    check_prefix,
    frame_progress,
    register,
    upload_outputs,
)
from xgpu.verification.images import disagreement


class RenderEngine(str, enum.Enum):
    CYCLES = "CYCLES"
    BLENDER_EEVEE = "BLENDER_EEVEE"


class RenderDevice(str, enum.Enum):
    OPTIX = "OPTIX"
    CUDA = "CUDA"
    HIP = "HIP"
    CPU = "CPU"


class OutputFormat(str, enum.Enum):
    PNG = "PNG"
    OPEN_EXR = "OPEN_EXR"
    JPEG = "JPEG"


class BlenderRenderParams(BaseModel):
    model_id: int
    name: str | None = Field(default=None, max_length=200)
    frame_start: int = Field(default=1, ge=0)
    frame_end: int = Field(default=1, ge=0)
    frames_per_task: int = Field(default=10, ge=1, le=10_000)
    engine: RenderEngine = RenderEngine.CYCLES
    device: RenderDevice = RenderDevice.OPTIX
    resolution_x: int | None = Field(default=None, ge=16, le=16_384)
    resolution_y: int | None = Field(default=None, ge=16, le=16_384)
    samples: int | None = Field(default=None, ge=1, le=100_000)
    output_format: OutputFormat = OutputFormat.PNG
    min_gpu_memory_mb: int = Field(default=0, ge=0)

    model_config = {"protected_namespaces": ()}

    @model_validator(mode="after")
    def _frames(self):
        if self.frame_end < self.frame_start:
            raise ValueError("frame_end must be >= frame_start")
        if self.frame_end - self.frame_start + 1 > 100_000:
            raise ValueError("at most 100000 frames per job")
        return self


def frame_chunks(start: int, end: int, size: int) -> list[tuple[int, int]]:
    return [(s, min(s + size - 1, end)) for s in range(start, end + 1, size)]


# File extension Blender gives each format; formats without one here are not checked.
FRAME_EXTENSIONS = {OutputFormat.PNG: "png", OutputFormat.JPEG: "jpg"}
MAX_CHECKED_FRAME_BYTES = 64 * 1024 * 1024


def frame_file(frame: int, output_format: OutputFormat) -> str:
    """Name Blender writes for ``-o /work/out/frame_####``."""
    return f"frame_{frame:04d}.{FRAME_EXTENSIONS[output_format]}"


class BlenderRender(Workload):
    name = "blender-render"
    params_model = BlenderRenderParams
    description = "Render a frame range of a .blend file, split into chunks rendered in parallel."

    def validate(self, db, user, raw_params):
        params: BlenderRenderParams = super().validate(db, user, raw_params)
        model = db.query(ThreeDModel).filter(ThreeDModel.id == params.model_id).first()
        if not model:
            raise WorkloadError("3D model not found", status_code=404)
        if not can_read(db, user, model, THREE_D_MODELS):
            raise WorkloadError("Not enough permissions for this 3D model", status_code=403)
        if (model.extension or "").lower().lstrip(".") != "blend":
            raise WorkloadError("blender-render needs a .blend model")
        return params

    def resolve(self, db, params: BlenderRenderParams, storage) -> dict:
        model = db.query(ThreeDModel).filter(ThreeDModel.id == params.model_id).first()
        return {"_model_path": model.path}

    def requirements(self, params: BlenderRenderParams) -> Requirements:
        return Requirements(gpu=params.device != RenderDevice.CPU, min_gpu_memory_mb=params.min_gpu_memory_mb)

    def plan(self, params: BlenderRenderParams) -> list[GroupSpec]:
        return [
            GroupSpec(tasks=[TaskSpec(spec={"frame_start": s, "frame_end": e})])
            for s, e in frame_chunks(params.frame_start, params.frame_end, params.frames_per_task)
        ]

    @staticmethod
    def output_prefix(job) -> str:
        return f"{job.user_id}/renders/{job.id}/"

    def build_command(self, params: BlenderRenderParams, frame_start: int, frame_end: int) -> list[str]:
        settings_expr = ["import bpy", "s = bpy.context.scene"]
        if params.resolution_x:
            settings_expr.append(f"s.render.resolution_x = {params.resolution_x}")
        if params.resolution_y:
            settings_expr.append(f"s.render.resolution_y = {params.resolution_y}")
        if params.resolution_x or params.resolution_y:
            settings_expr.append("s.render.resolution_percentage = 100")
        if params.samples and params.engine == RenderEngine.CYCLES:
            settings_expr.append(f"s.cycles.samples = {params.samples}")
        command = ["blender", "-b", f"{WORK_IN}/scene.blend"]
        if len(settings_expr) > 2:
            command += ["--python-expr", "; ".join(settings_expr)]
        command += [
            "-o", f"{WORK_OUT}/frame_####",
            "-F", params.output_format.value,
            "-E", params.engine.value,
            "-s", str(frame_start),
            "-e", str(frame_end),
            "-a",
        ]  # fmt: skip
        if params.engine == RenderEngine.CYCLES:
            command += ["--", "--cycles-device", params.device.value]
        return command

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: BlenderRenderParams = self.parse(ctx.job.params)
        spec = ctx.task.spec
        model_path = ctx.job.params.get("_model_path")
        prefix = check_prefix(ctx.job, ctx.task) if ctx.task.is_check else self.output_prefix(ctx.job)
        return Assignment(
            image=get_settings().blender_image,
            command=self.build_command(params, spec["frame_start"], spec["frame_end"]),
            inputs=[{"url": ctx.storage.presign_get(model_path), "path": f"{WORK_IN}/scene.blend"}],
            outputs=upload_outputs(ctx.storage, prefix),
            progress=frame_progress(r"Fra:(\d+)", spec["frame_start"], spec["frame_end"]),
        )

    # --- result verification: one random frame of the chunk, rendered again elsewhere -----------

    def check_spec(self, params: BlenderRenderParams, spec: dict, rng) -> dict | None:
        if params.output_format not in FRAME_EXTENSIONS:  # EXR: no image comparison yet
            return None
        frame = rng.randint(spec["frame_start"], spec["frame_end"])
        return {"frame_start": frame, "frame_end": frame}

    def compare(self, storage, job, task, check) -> str | None:
        params: BlenderRenderParams = self.parse(job.params)
        name = frame_file(check.spec["frame_start"], params.output_format)
        original = storage.read(self.output_prefix(job) + name, MAX_CHECKED_FRAME_BYTES)
        again = storage.read(check_prefix(job, check) + name, MAX_CHECKED_FRAME_BYTES)
        difference = disagreement(original, again)
        return f"{name}: {difference}" if difference else None

    def finalize(self, db, job) -> dict:
        params: BlenderRenderParams = self.parse(job.params)
        model = db.query(ThreeDModel).filter(ThreeDModel.id == params.model_id).first()
        render = ThreeDRender(
            user_id=job.user_id,
            model_id=params.model_id,
            job_id=job.id,
            name=params.name or f"{model.name if model else 'render'}-{job.id[:8]}",
            path=self.output_prefix(job),
        )
        db.add(render)
        db.flush()
        return {"render_id": render.id, "path": render.path, "frames": params.frame_end - params.frame_start + 1}


register(BlenderRender())
