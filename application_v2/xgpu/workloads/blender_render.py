"""Blender render farm workload: a frame range split into independent chunks.

Each chunk is a task group of size 1 running the stock Blender CLI in a container:

    blender -b /work/in/scene.blend --python-expr <settings> -E CYCLES -o /work/out/frame_####
            -F PNG -s <start> -e <end> -a -- --cycles-device OPTIX
"""

from __future__ import annotations

import enum

from pydantic import Field, model_validator

from xgpu.catalog.models import ThreeDModel, ThreeDRender
from xgpu.verification.images import compare_stored_frames
from xgpu.workloads.base import (
    WORK_OUT,
    Assignment,
    AssignmentContext,
    GroupSpec,
    TaskSpec,
    check_prefix,
    frame_progress,
    register,
    upload_outputs,
)
from xgpu.workloads.blender import BlenderSceneParams, BlenderWorkload, blender_command, scene_settings


class OutputFormat(str, enum.Enum):
    PNG = "PNG"
    OPEN_EXR = "OPEN_EXR"
    JPEG = "JPEG"


class BlenderRenderParams(BlenderSceneParams):
    frame_start: int = Field(default=1, ge=0)
    frame_end: int = Field(default=1, ge=0)
    frames_per_task: int = Field(default=10, ge=1, le=10_000)
    output_format: OutputFormat = OutputFormat.PNG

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


def frame_file(frame: int, output_format: OutputFormat) -> str:
    """Name Blender writes for ``-o /work/out/frame_####``."""
    return f"frame_{frame:04d}.{FRAME_EXTENSIONS[output_format]}"


class BlenderRender(BlenderWorkload):
    name = "blender-render"
    params_model = BlenderRenderParams
    description = "Render a frame range of a .blend file, split into chunks rendered in parallel."

    def plan(self, params: BlenderRenderParams, resolved=None) -> list[GroupSpec]:
        return [
            GroupSpec(tasks=[TaskSpec(spec={"frame_start": s, "frame_end": e})])
            for s, e in frame_chunks(params.frame_start, params.frame_end, params.frames_per_task)
        ]

    @staticmethod
    def output_prefix(job) -> str:
        return f"{job.user_id}/renders/{job.id}/"

    def build_command(self, params: BlenderRenderParams, frame_start: int, frame_end: int) -> list[str]:
        settings = scene_settings(params)
        python = "; ".join(["import bpy", "s = bpy.context.scene", *settings]) if settings else None
        args = [
            "-o", f"{WORK_OUT}/frame_####",
            "-F", params.output_format.value,
            "-s", str(frame_start),
            "-e", str(frame_end),
            "-a",
        ]  # fmt: skip
        return blender_command(params, python, args)

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: BlenderRenderParams = self.parse(ctx.job.params)
        spec = ctx.task.spec
        prefix = check_prefix(ctx.job, ctx.task) if ctx.task.is_check else self.output_prefix(ctx.job)
        return Assignment(
            image=self.image(),
            command=self.build_command(params, spec["frame_start"], spec["frame_end"]),
            inputs=self.scene_input(ctx),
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
        return compare_stored_frames(storage, self.output_prefix(job) + name, check_prefix(job, check) + name)

    def finalize(self, db, storage, job) -> dict:
        params: BlenderRenderParams = self.parse(job.params)
        model = db.query(ThreeDModel).filter(ThreeDModel.id == params.model_id).first()
        render = ThreeDRender(
            user_id=job.user_id,
            model_id=model.id if model else None,  # the model may have been deleted while rendering
            job_id=job.id,
            name=params.name or f"{model.name if model else 'render'}-{job.id[:8]}",
            path=self.output_prefix(job),
        )
        db.add(render)
        db.flush()
        return {"render_id": render.id, "path": render.path, "frames": params.frame_end - params.frame_start + 1}


register(BlenderRender())
