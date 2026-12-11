"""Any command in an allowed image, as one task or many replicas: scientific simulations (GROMACS,
OpenFOAM), Monte Carlo, parameter studies.

The image must be on the operator's list (``XGPU_CONTAINER_IMAGES``, plus the inference image):
nodes run what the backend hands them, so users cannot pick arbitrary images. The command runs
in the usual sandbox (no network, read-only root, non-root). Nodes take it only when their agent
lists the ``container-batch`` capability.

A job is ``tasks`` independent tasks (replicas). Each one gets

    XGPU_TASK_INDEX, XGPU_TASK_COUNT   its place among the replicas
    XGPU_SEED                          a seed drawn from (seed, index): replicas differ, re-runs agree
    XGPU_DATA_DIR                      the input dataset (its file names kept), if any
    XGPU_OUTPUT_DIR                    /work/out -> tasks/<index>/ of the job's dataset
    XGPU_CHECKPOINT_DIR                /work/out/checkpoints: uploaded while it runs
    XGPU_RESUME_DIR                    what an earlier attempt of this task uploaded there

e.g. GROMACS: ``gmx mdrun -s /work/in/data/topol.tpr -deffnm /work/out/checkpoints/md -cpi
/work/in/checkpoints/md.cpt``. The output is one sealed dataset; each replica's ``metrics.json``
is averaged into the job result (``metrics.*`` with ``replicas``), e.g. a Monte Carlo estimate.
Not verified by a re-run: the command is the user's, its determinism unknown.
"""

from __future__ import annotations

import random

from pydantic import BaseModel, Field, field_validator

from xgpu.catalog.models import Dataset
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
    permille_progress,
    register,
    upload_outputs,
)
from xgpu.workloads.inputs import (
    CHECKPOINTS,
    RESUME_DIR,
    folder_files,
    folder_inputs,
    readable_dataset,
    resume_inputs,
)
from xgpu.workloads.outputs import METRICS_FILE, dataset_prefix, register_dataset, stored_metrics

DATA_DIR = f"{WORK_IN}/data"
MAX_COMMAND_BYTES = 16 * 1024
MAX_METRICS_READ = 100  # replicas whose metrics.json is averaged into the result


class ContainerBatchParams(BaseModel):
    image: str = Field(description="Image to run: one the operator allows (XGPU_CONTAINER_IMAGES)")
    command: list[str] = Field(min_length=1, max_length=200, description="Command and its arguments")
    input_dataset_id: int | None = Field(default=None, description="Sealed dataset in /work/in/data")
    tasks: int = Field(default=1, ge=1, le=1_000, description="Independent replicas (e.g. Monte Carlo)")
    seed: int = Field(default=0, ge=0)
    gpu: bool = Field(default=True, description="The command needs a GPU")
    gpu_count: int | None = Field(default=None, ge=0, le=16, description="Number of GPUs per replica (defaults to 1 when gpu=true)")
    min_gpu_memory_mb: int = Field(default=0, ge=0)
    cpu_cores: float = Field(default=0.0, ge=0.0, le=512.0, description="Required CPU cores per replica (0 = slot default)")
    ram_mb: int = Field(default=0, ge=0, le=2_097_152, description="Required RAM in MiB per replica (0 = slot default)")
    accelerator_vendor: str | None = Field(default=None, max_length=32)
    accelerator_models: list[str] = Field(default_factory=list, max_length=16)
    preferred_accelerator_models: list[str] = Field(default_factory=list, max_length=16)
    name: str | None = Field(default=None, max_length=200, description="Name of the result dataset")

    @field_validator("command")
    @classmethod
    def small_command(cls, value: list[str]) -> list[str]:
        if sum(len(arg.encode()) for arg in value) > MAX_COMMAND_BYTES:
            raise ValueError(f"at most {MAX_COMMAND_BYTES // 1024} KiB of command together")
        return value


def image_allowed(image: str, allowed: tuple[str, ...]) -> bool:
    """``repo:tag`` entries match exactly; a bare ``repo`` matches any tag or digest of it."""
    return any(image == entry or image.startswith((f"{entry}:", f"{entry}@sha256:")) for entry in allowed)


def task_seed(seed: int, index: int) -> int:
    return random.Random(f"xgpu:container-batch:{seed}:{index}").randrange(2**31)


def mean_metrics(replicas: list[dict[str, float]]) -> dict[str, float]:
    """Each numeric metric averaged over the replicas that report it, plus their count."""
    totals: dict[str, list[float]] = {}
    for metrics in replicas:
        for name, value in metrics.items():
            totals.setdefault(name, []).append(value)
    result = {name: sum(values) / len(values) for name, values in totals.items()}
    return {**result, "replicas": len([m for m in replicas if m])}


class ContainerBatch(Workload):
    name = "container-batch"
    params_model = ContainerBatchParams
    checkpoint_grace_seconds = 60
    user_supplied_image = True
    description = (
        "Run a command in an allowed image (GROMACS, OpenFOAM, Python...), once or as many "
        "replicas with their own seeds (Monte Carlo). The outputs become a dataset."
    )

    def validate(self, db, user, raw_params):
        params: ContainerBatchParams = super().validate(db, user, raw_params)
        settings = get_settings()
        if not image_allowed(params.image, (*settings.container_images, settings.inference_image)):
            raise WorkloadError(f"Image {params.image!r} is not allowed here (XGPU_CONTAINER_IMAGES)")
        if params.input_dataset_id is not None:
            readable_dataset(db, user, params.input_dataset_id)
        return params

    def resolve(self, db, params: ContainerBatchParams, storage) -> dict:
        if params.input_dataset_id is None:
            return {}
        data = db.get(Dataset, params.input_dataset_id)
        files = folder_files(storage, data.storage_prefix, "dataset")
        return {"_data_prefix": data.storage_prefix, "_data_files": files}

    def requirements(self, params: ContainerBatchParams) -> Requirements:
        gpu_count = params.gpu_count if params.gpu_count is not None else (1 if params.gpu else 0)
        return Requirements(
            gpu=gpu_count > 0,
            gpu_count=gpu_count,
            min_gpu_memory_mb=params.min_gpu_memory_mb,
            cpu_cores=params.cpu_cores,
            ram_mb=params.ram_mb,
            accelerator_vendor=params.accelerator_vendor,
            accelerator_models=tuple(params.accelerator_models),
            preferred_accelerator_models=tuple(params.preferred_accelerator_models),
        )

    def plan(self, params: ContainerBatchParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={"index": index})]) for index in range(params.tasks)]

    @staticmethod
    def output_prefix(job) -> str:
        return dataset_prefix(job)

    @classmethod
    def task_prefix(cls, job, index: int) -> str:
        return f"{cls.output_prefix(job)}tasks/{index:05d}/"

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: ContainerBatchParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        index = ctx.task.spec["index"]
        prefix = self.task_prefix(ctx.job, index)
        inputs = []
        if "_data_files" in stored:
            inputs = folder_inputs(ctx.storage, stored["_data_prefix"], stored["_data_files"], DATA_DIR)
        outputs = upload_outputs(ctx.storage, prefix)
        outputs["sync_dirs"] = [CHECKPOINTS]
        return Assignment(
            image=params.image,
            command=list(params.command),
            env={
                "XGPU_TASK_INDEX": str(index),
                "XGPU_TASK_COUNT": str(params.tasks),
                "XGPU_SEED": str(task_seed(params.seed, index)),
                "XGPU_DATA_DIR": DATA_DIR,
                "XGPU_OUTPUT_DIR": WORK_OUT,
                "XGPU_CHECKPOINT_DIR": f"{WORK_OUT}/{CHECKPOINTS}",
                "XGPU_RESUME_DIR": RESUME_DIR,
            },
            inputs=inputs + resume_inputs(ctx.storage, prefix),
            outputs=outputs,
            progress=permille_progress(),
        )

    def finalize(self, db, storage, job) -> dict:
        params: ContainerBatchParams = self.parse(job.params)
        prefix = self.output_prefix(job)
        keys = set(storage.list(prefix))
        files = len(keys)
        dataset = register_dataset(
            db,
            job,
            name=params.name or f"{params.image.rsplit('/', 1)[-1]} {job.id[:8]}",
            description=f"container-batch {params.image}, {params.tasks} task(s)",
            file_count=files,
        )
        replicas = [
            stored_metrics(storage, self.task_prefix(job, index) + METRICS_FILE)
            for index in range(min(params.tasks, MAX_METRICS_READ))
            if self.task_prefix(job, index) + METRICS_FILE in keys
        ]
        return {"path": prefix, "dataset_id": dataset.id, "files": files, "metrics": mean_metrics(replicas)}


register(ContainerBatch())
