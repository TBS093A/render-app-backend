"""3D models from photos: a dataset of images becomes a model of the 3D catalog.

Methods (one task each; the photos land in /work/in/images, scratch space is /work/tmp):

    points   COLMAP sparse reconstruction -> coloured point cloud; runs on CPU too
    mesh     COLMAP dense reconstruction and Poisson meshing (needs CUDA)
    splat    nerfstudio splatfacto: Gaussian Splatting on COLMAP poses (needs CUDA)

Each writes ``model.ply``. The COLMAP methods also write the recovered cameras (``cameras/``:
cameras.txt, images.txt, points3D.txt), e.g. for NeRF or splat training elsewhere. The output
under ``<user>/3d_models/jobs/<job>/`` becomes a ``ply`` model of the job's owner (Blender
workloads do not take it: they render .blend scenes). Not verified by a re-run: reconstruction is
not bit-reproducible across GPUs.
"""

from __future__ import annotations

import shlex
from enum import Enum

from pydantic import BaseModel, Field

from xgpu.catalog.models import Dataset, ThreeDModel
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
    register,
    upload_outputs,
)
from xgpu.workloads.inputs import dataset_files, dataset_inputs, readable_dataset

IMAGES_DIR = f"{WORK_IN}/images"
SCRATCH = "/work/tmp"
MODEL_FILE = "model.ply"
PHOTO_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "tif", "tiff"})
MIN_PHOTOS = 3


class Method(str, Enum):
    POINTS = "points"
    MESH = "mesh"
    SPLAT = "splat"


class Quality(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    EXTREME = "extreme"


class PhotogrammetryParams(BaseModel):
    dataset_id: int = Field(description="Sealed dataset of photos (.jpg, .png, .tif) of one object or scene")
    method: Method = Field(default=Method.MESH, description="points (CPU too), mesh or splat (CUDA)")
    quality: Quality = Field(default=Quality.MEDIUM, description="COLMAP quality preset")
    splat_iterations: int = Field(default=7_000, ge=500, le=100_000, description="splat: training steps")
    name: str | None = Field(default=None, max_length=200, description="Name of the 3D model")


def colmap_script(method: Method, quality: Quality, gpu: bool) -> list[str]:
    """Shell lines: COLMAP's automatic reconstruction, then model.ply and the cameras into /work/out."""
    workspace = f"{SCRATCH}/colmap"
    dense = method == Method.MESH
    lines = [
        f"mkdir -p {workspace}",
        f"colmap automatic_reconstructor --workspace_path {workspace} --image_path {IMAGES_DIR}"
        f" --quality {quality.value} --dense {int(dense)} --mesher poisson --use_gpu {int(gpu)}",
        f"test -d {workspace}/sparse/0 || {{ echo 'COLMAP registered too few photos' >&2; exit 3; }}",
        f"mkdir -p {WORK_OUT}/cameras",
        f"colmap model_converter --input_path {workspace}/sparse/0 --output_path {WORK_OUT}/cameras --output_type TXT",
    ]
    if dense:
        lines.append(f"cp {workspace}/dense/0/meshed-poisson.ply {WORK_OUT}/{MODEL_FILE}")
    else:
        lines.append(
            f"colmap model_converter --input_path {workspace}/sparse/0"
            f" --output_path {WORK_OUT}/{MODEL_FILE} --output_type PLY"
        )
    return lines


def splat_script(iterations: int) -> list[str]:
    """Shell lines: nerfstudio's COLMAP processing, splatfacto training, the splat as model.ply."""
    data, runs = f"{SCRATCH}/ns-data", f"{SCRATCH}/ns-runs"
    return [
        f"export HOME={SCRATCH}",  # caches of torch and nerfstudio (read-only root)
        f"ns-process-data images --data {IMAGES_DIR} --output-dir {data}",
        f"ns-train splatfacto --data {data} --output-dir {runs} --max-num-iterations {iterations}"
        " --viewer.quit-on-train-completion True --vis tensorboard",
        f'config=$(ls {runs}/*/splatfacto/*/config.yml | head -n 1)',
        f'ns-export gaussian-splat --load-config "$config" --output-dir {SCRATCH}/export',
        f"cp {SCRATCH}/export/splat.ply {WORK_OUT}/{MODEL_FILE}",
    ]


class Photogrammetry(Workload):
    name = "photogrammetry"
    params_model = PhotogrammetryParams
    description = (
        "3D model from photos: COLMAP point cloud or Poisson mesh, or a Gaussian splat "
        "(nerfstudio). The result becomes a .ply model of the 3D catalog."
    )

    def validate(self, db, user, raw_params):
        params: PhotogrammetryParams = super().validate(db, user, raw_params)
        readable_dataset(db, user, params.dataset_id)
        return params

    def resolve(self, db, params: PhotogrammetryParams, storage) -> dict:
        photos = dataset_files(storage, db.get(Dataset, params.dataset_id), PHOTO_EXTENSIONS)
        if len(photos) < MIN_PHOTOS:
            raise WorkloadError(f"Photogrammetry needs at least {MIN_PHOTOS} photos, the dataset has {len(photos)}")
        return {"_photos": photos}

    def requirements(self, params: PhotogrammetryParams) -> Requirements:
        return Requirements(gpu=params.method != Method.POINTS)

    def plan(self, params: PhotogrammetryParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={})])]

    @staticmethod
    def output_prefix(job) -> str:
        return f"{job.user_id}/3d_models/jobs/{job.id}/"

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: PhotogrammetryParams = self.parse(ctx.job.params)
        settings = get_settings()
        if params.method == Method.SPLAT:
            image, lines = settings.splat_image, splat_script(params.splat_iterations)
        else:
            gpu = params.method == Method.MESH
            image, lines = settings.colmap_image, colmap_script(params.method, params.quality, gpu)
        photos = ctx.job.params["_photos"]
        return Assignment(
            image=image,
            command=["sh", "-c", "\n".join(["set -eu", f"mkdir -p {shlex.quote(SCRATCH)}", *lines])],
            inputs=dataset_inputs(ctx.storage, photos, range(len(photos)), IMAGES_DIR),
            outputs=upload_outputs(ctx.storage, self.output_prefix(ctx.job)),
        )

    def finalize(self, db, storage, job) -> dict:
        from xgpu.workloads.outputs import resolve_task_output_key

        params: PhotogrammetryParams = self.parse(job.params)
        prefix = self.output_prefix(job)
        work_task = next((t for t in job.tasks if not t.is_check), None)
        path = (
            resolve_task_output_key(storage, prefix, work_task, MODEL_FILE)
            if work_task is not None
            else prefix + MODEL_FILE
        )
        size_prefix = path.rsplit("/", 1)[0] + "/"
        size_mb = storage.sizes(size_prefix).get(path, 0) / 2**20
        model = ThreeDModel(
            user_id=job.user_id,
            name=params.name or f"{params.method.value} {job.id[:8]}",
            extension="ply",
            size=f"{size_mb:.2f}",
            path=path,
        )
        db.add(model)
        db.flush()
        return {"path": path, "three_d_model_id": model.id, "method": params.method.value}


register(Photogrammetry())
