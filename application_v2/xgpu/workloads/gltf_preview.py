"""glTF previews: turntable thumbnails and product shots of a .glb/.gltf model, next to Blender.

One task runs the wgpu renderer of ``XGPU_GLTF_PREVIEW_IMAGE`` (render-app-scripts
images/gltf-preview):

    gltf-preview --input /work/in/model.glb --output-dir /work/out --views 8 --width 1024 ...

It writes ``view_0001.png`` … (view 1 faces the model's front, the camera then orbits around
the up axis) and prints ``view N/M`` per image. Without a GPU it renders on the CPU (Mesa
lavapipe), so it is not GPU-only by default. The images become a render of the 3D catalog.
A .gltf must be self-contained (buffers and textures embedded as data URIs): only the one file
is downloaded. Not verified by a re-run: CPU and GPU rasterisers differ in the last bits.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from xgpu.catalog.models import ThreeDModel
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
    frame_progress,
    register,
    upload_outputs,
)
from xgpu.workloads.inputs import readable_model
from xgpu.workloads.outputs import register_render, render_prefix

GLTF = frozenset({"glb", "gltf"})


def view_file(view: int) -> str:
    """Name the renderer gives view ``view`` (1-based)."""
    return f"view_{view:04d}.png"


class GltfPreviewParams(BaseModel):
    model_id: int
    name: str | None = Field(default=None, max_length=200)
    views: int = Field(default=8, ge=1, le=72)
    resolution_x: int = Field(default=1024, ge=64, le=4096)
    resolution_y: int = Field(default=1024, ge=64, le=4096)
    background: str = Field(default="#ffffff", pattern=r"^(#[0-9a-fA-F]{6}|transparent)$")
    elevation: float = Field(default=20.0, ge=-89.0, le=89.0)
    fov: float = Field(default=35.0, ge=5.0, le=120.0)
    gpu: bool = False  # True: only nodes with a GPU (faster on large models and resolutions)

    model_config = {"protected_namespaces": ()}


class GltfPreview(Workload):
    name = "gltf-preview"
    params_model = GltfPreviewParams
    description = "Turntable previews of a glTF/GLB model rendered with wgpu (works on CPU nodes too)."

    def validate(self, db, user, raw_params):
        params: GltfPreviewParams = super().validate(db, user, raw_params)
        readable_model(db, user, params.model_id, GLTF, self.name)
        return params

    def resolve(self, db, params: GltfPreviewParams, storage) -> dict:
        """The model's key and type, frozen: a binary .glb and a JSON .gltf load differently."""
        model = db.get(ThreeDModel, params.model_id)
        return {"_model_path": model.path, "_model_extension": model.extension.lower().lstrip(".")}

    def requirements(self, params: GltfPreviewParams) -> Requirements:
        return Requirements(gpu=params.gpu)

    def plan(self, params: GltfPreviewParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={})])]

    @staticmethod
    def output_prefix(job) -> str:
        return render_prefix(job)

    @staticmethod
    def command(params: GltfPreviewParams, model_path: str) -> list[str]:
        return [
            "gltf-preview",
            "--input", model_path,
            "--output-dir", WORK_OUT,
            "--views", str(params.views),
            "--width", str(params.resolution_x),
            "--height", str(params.resolution_y),
            "--background", params.background,
            "--elevation", f"{params.elevation:g}",
            "--fov", f"{params.fov:g}",
        ]  # fmt: skip

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: GltfPreviewParams = self.parse(ctx.job.params)
        model_path = f"{WORK_IN}/model.{ctx.job.params['_model_extension']}"
        return Assignment(
            image=get_settings().gltf_preview_image,
            command=self.command(params, model_path),
            inputs=[{"url": ctx.storage.presign_get(ctx.job.params["_model_path"]), "path": model_path}],
            outputs=upload_outputs(ctx.storage, self.output_prefix(ctx.job)),
            progress=frame_progress(r"view (\d+)/", 1, params.views),
        )

    def finalize(self, db, storage, job) -> dict:
        from xgpu.workloads.outputs import resolve_task_output_key

        params: GltfPreviewParams = self.parse(job.params)
        render = register_render(db, job, params.model_id, params.name)
        work_task = next((t for t in job.tasks if not t.is_check), None)
        thumbnail = (
            resolve_task_output_key(storage, render.path, work_task, view_file(1))
            if work_task is not None
            else render.path + view_file(1)
        )
        return {
            "render_id": render.id,
            "path": render.path,
            "views": params.views,
            "thumbnail": thumbnail,
        }


register(GltfPreview())
