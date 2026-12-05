"""Synthetic training data from a Blender scene: randomised camera and sun, labelled images.

Image indices 0..images-1 are split into chunks; each chunk is a task running the stock Blender
CLI with the script in ``blender_scripts/synthetic.py``:

    blender -b /work/in/scene.blend --python-expr "<settings>; ARGS = {...}; <script>"
            -E CYCLES -- --cycles-device OPTIX

Each image is drawn from (seed, index) only, so a chunk can run anywhere and any image can be
re-rendered identically. Output under ``<user>/datasets/<job>/``: ``images/img_<index>.png``,
with ``segmentation`` also ``passes/img_<index>.exr`` (object id, depth), and one COCO file per
chunk, ``labels/coco_<start>_<end>.json`` (masks and boxes of the visible part, categories, plus
camera pose, intrinsics and sun per image). The files are not merged into one COCO file (that
would mean reading every chunk inside the scheduler pass); COCO files with disjoint image ids
are merged by concatenating ``images`` and ``annotations``.
"""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import Field, model_validator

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
from xgpu.workloads.blender import (
    BlenderSceneParams,
    BlenderWorkload,
    RenderEngine,
    blender_command,
    scene_settings,
)

SCRIPT = (Path(__file__).parent / "blender_scripts" / "synthetic.py").read_text()

# (lower, upper) parameter pairs drawn from per image
RANGES = {
    "camera_distance": ("camera_distance_min", "camera_distance_max"),
    "camera_elevation": ("camera_elevation_min", "camera_elevation_max"),
    "focal_length": ("focal_length_min", "focal_length_max"),
    "sun_strength": ("sun_strength_min", "sun_strength_max"),
    "background_strength": ("background_strength_min", "background_strength_max"),
}


class BlenderSyntheticParams(BlenderSceneParams):
    images: int = Field(default=100, ge=1, le=100_000)
    images_per_task: int = Field(default=25, ge=1, le=1_000)
    seed: int = Field(default=0, ge=0, le=2**31 - 1, description="Same seed and scene: the same dataset")
    collection: str | None = Field(
        default=None, max_length=200, description="Label only the meshes of this collection (default: all)"
    )
    camera_distance_min: float = Field(
        default=1.1, gt=0, le=100, description="1 = the labelled objects just fill the frame, 2 = twice as far"
    )
    camera_distance_max: float = Field(default=2.5, gt=0, le=100)
    camera_elevation_min: float = Field(default=5.0, ge=-89, le=89, description="Degrees above the horizon")
    camera_elevation_max: float = Field(default=60.0, ge=-89, le=89)
    focal_length_min: float = Field(default=35.0, ge=5, le=300, description="Millimetres")
    focal_length_max: float = Field(default=50.0, ge=5, le=300)
    sun_strength_min: float = Field(default=1.0, ge=0, le=1_000)
    sun_strength_max: float = Field(default=5.0, ge=0, le=1_000)
    segmentation: bool = Field(
        default=True,
        description="Masks (COCO RLE), boxes of the visible part and depth (Cycles only)",
    )
    # domain randomisation (off by default: the scene as modelled)
    object_yaw_max: float = Field(
        default=0.0, ge=0, le=180, description="Degrees each labelled object turns around its vertical axis (±)"
    )
    material_variation: float = Field(
        default=0.0, ge=0, le=1, description="0: materials as modelled, 1: any hue, saturation and brightness shifts"
    )
    random_background: bool = Field(default=False, description="A random world colour behind the objects")
    background_strength_min: float = Field(default=0.2, ge=0, le=100)
    background_strength_max: float = Field(default=1.5, ge=0, le=100)

    @model_validator(mode="after")
    def _ranges(self):
        for name, (low, high) in RANGES.items():
            if getattr(self, low) > getattr(self, high):
                raise ValueError(f"{low} must be <= {high}")
        if self.segmentation and self.engine != RenderEngine.CYCLES:
            raise ValueError("segmentation needs the CYCLES engine (object index pass)")
        return self


def index_chunks(count: int, size: int) -> list[tuple[int, int]]:
    return [(start, min(start + size, count) - 1) for start in range(0, count, size)]


def image_file(index: int) -> str:
    return f"images/img_{index:06d}.png"


class BlenderSynthetic(BlenderWorkload):
    name = "blender-synthetic"
    params_model = BlenderSyntheticParams
    description = (
        "Synthetic training data: renders of a .blend scene from random cameras and lighting, "
        "with COCO labels (masks, boxes, depth, camera pose); optionally random object poses, "
        "materials and backgrounds."
    )

    def plan(self, params: BlenderSyntheticParams) -> list[GroupSpec]:
        return [
            GroupSpec(tasks=[TaskSpec(spec={"start": s, "end": e})])
            for s, e in index_chunks(params.images, params.images_per_task)
        ]

    @staticmethod
    def output_prefix(job) -> str:
        return f"{job.user_id}/datasets/{job.id}/"

    def script_args(self, params: BlenderSyntheticParams, start: int, end: int) -> dict:
        ranges = {key: [getattr(params, low), getattr(params, high)] for key, (low, high) in RANGES.items()}
        return {
            "out": WORK_OUT,
            "start": start,
            "end": end,
            "seed": params.seed,
            "collection": params.collection,
            "segmentation": params.segmentation,
            "object_yaw_max": params.object_yaw_max,
            "material_variation": params.material_variation,
            "random_background": params.random_background,
            **ranges,
        }

    def build_command(self, params: BlenderSyntheticParams, start: int, end: int) -> list[str]:
        settings = "\n".join(["import bpy", "s = bpy.context.scene", *scene_settings(params)])
        arguments = f"import json\nARGS = json.loads({json.dumps(self.script_args(params, start, end))!r})"
        return blender_command(params, f"{settings}\n{arguments}\n{SCRIPT}", [])

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: BlenderSyntheticParams = self.parse(ctx.job.params)
        spec = ctx.task.spec
        prefix = check_prefix(ctx.job, ctx.task) if ctx.task.is_check else self.output_prefix(ctx.job)
        return Assignment(
            image=self.image(),
            command=self.build_command(params, spec["start"], spec["end"]),
            inputs=self.scene_input(ctx),
            outputs=upload_outputs(ctx.storage, prefix),
            progress=frame_progress(r"Synth:(\d+)", spec["start"], spec["end"]),
        )

    # --- result verification: one random image of the chunk, generated again elsewhere ----------

    def check_spec(self, params: BlenderSyntheticParams, spec: dict, rng) -> dict | None:
        index = rng.randint(spec["start"], spec["end"])
        return {"start": index, "end": index}

    def compare(self, storage, job, task, check) -> str | None:
        name = image_file(check.spec["start"])
        return compare_stored_frames(storage, self.output_prefix(job) + name, check_prefix(job, check) + name)

    def finalize(self, db, job) -> dict:
        params: BlenderSyntheticParams = self.parse(job.params)
        prefix = self.output_prefix(job)
        return {
            "path": prefix,
            "images": params.images,
            "label_files": len(index_chunks(params.images, params.images_per_task)),  # labels/coco_<s>_<e>.json
            "seed": params.seed,
        }


register(BlenderSynthetic())
