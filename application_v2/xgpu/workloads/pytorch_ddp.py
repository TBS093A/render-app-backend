"""Multi-node PyTorch training (DDP, FSDP: anything ``torchrun`` starts) as a gang.

The user's training code is a sealed dataset (a folder with e.g. ``train.py``), the training data
optionally another one; both are frozen at submission and downloaded under their own, checked
names. A job is one task group of ``nodes`` tasks that start together on one site (see
``scheduling.placement``); every node runs

    torchrun --nnodes N --nproc_per_node G --rdzv-backend=c10d --rdzv-endpoint=<node 0>:P \\
        --rdzv-id=<job> --max-restarts=K /work/in/code/<entrypoint> <args>

in ``XGPU_INFERENCE_IMAGE``. The rendezvous endpoint is the ``address`` node 0's agent announced
(its site overlay IP, e.g. WireGuard): a multi-node gang runs on the host network (``network`` of
the assignment) instead of the sandbox without network, so the ranks reach each other. With
``max_restarts`` a crashed rank restarts every rank of the gang within the attempt (elastic
agent); a lost node restarts the whole gang as new attempts.

What the script gets (environment):

    XGPU_NODE_RANK                  this node's place in the gang: node 0's output is the job's
                                    (torch's global RANK may be on another node after a rendezvous)
    XGPU_CODE_DIR, XGPU_DATA_DIR    the code and the data
    XGPU_OUTPUT_DIR                 /work/out: node 0's files become the job's dataset
    XGPU_CHECKPOINT_DIR             /work/out/checkpoints: uploaded while training runs
    XGPU_RESUME_DIR                 /work/in/checkpoints: the checkpoints of an earlier attempt

Checkpoints are mandatory for long runs: when a node is lost the whole gang restarts (a new
attempt of every rank), and the new attempt downloads what the last one uploaded. The script
resumes from XGPU_RESUME_DIR when it has files. ``metrics.json`` in the output becomes the job
result (``metrics.*``), so a sweep can optimise it. Not verified by a re-run (as costly as the
job, not bit-exact).
"""

from __future__ import annotations

import re
import zlib

from pydantic import BaseModel, Field, field_validator

from xgpu.catalog.models import Dataset
from xgpu.config import get_settings
from xgpu.workloads.ai import OFFLINE_ENV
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

CODE_DIR = f"{WORK_IN}/code"
DATA_DIR = f"{WORK_IN}/data"
# torchrun's rendezvous port on rank 0: one per job, so two gangs can share a node
BASE_PORT, PORTS = 29_500, 500
MAX_ARGS_BYTES = 16 * 1024
_ENTRYPOINT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}(/[A-Za-z0-9_][A-Za-z0-9._-]{0,127})*\.py$")


class PytorchDdpParams(BaseModel):
    code_dataset_id: int = Field(description="Sealed dataset with the training code (a folder)")
    entrypoint: str = Field(default="train.py", description="Script in the code folder that torchrun starts")
    args: list[str] = Field(default_factory=list, max_length=100, description="Arguments of the script")
    data_dataset_id: int | None = Field(default=None, description="Sealed dataset with the training data")
    nodes: int = Field(default=2, ge=1, le=16, description="Nodes of one site that train together")
    gpus_per_node: int = Field(default=1, ge=1, le=16, description="Processes (GPUs) per node")
    max_restarts: int = Field(
        default=0,
        ge=0,
        le=10,
        description="Restarts of all ranks within an attempt after one crashed, before the gang fails",
    )
    min_gpu_memory_mb: int = Field(default=0, ge=0)
    cpu_cores: float = Field(default=0.0, ge=0.0, le=512.0, description="Required CPU cores per node (0 = slot default)")
    ram_mb: int = Field(default=0, ge=0, le=2_097_152, description="Required RAM in MiB per node (0 = slot default)")
    accelerator_vendor: str | None = Field(default=None, max_length=32)
    accelerator_models: list[str] = Field(default_factory=list, max_length=16)
    preferred_accelerator_models: list[str] = Field(default_factory=list, max_length=16)
    name: str | None = Field(default=None, max_length=200, description="Name of the result dataset")

    @field_validator("entrypoint")
    @classmethod
    def plain_path(cls, value: str) -> str:
        if not _ENTRYPOINT.match(value):
            raise ValueError("a .py file in the code folder (plain names, no '..')")
        return value

    @field_validator("args")
    @classmethod
    def small_args(cls, value: list[str]) -> list[str]:
        if sum(len(arg.encode()) for arg in value) > MAX_ARGS_BYTES:
            raise ValueError(f"at most {MAX_ARGS_BYTES // 1024} KiB of arguments together")
        return value


def master_port(job_id: str) -> int:
    return BASE_PORT + zlib.crc32(job_id.encode()) % PORTS


class PytorchDdp(Workload):
    name = "pytorch-ddp"
    params_model = PytorchDdpParams
    checkpoint_grace_seconds = 90
    description = (
        "Train with PyTorch on several nodes of one site at once (torchrun: DDP, FSDP). The code and "
        "the data are datasets; checkpoints survive a lost node, the output becomes a dataset."
    )

    def validate(self, db, user, raw_params):
        params: PytorchDdpParams = super().validate(db, user, raw_params)
        readable_dataset(db, user, params.code_dataset_id)
        if params.data_dataset_id is not None:
            readable_dataset(db, user, params.data_dataset_id)
        return params

    def resolve(self, db, params: PytorchDdpParams, storage) -> dict:
        code = db.get(Dataset, params.code_dataset_id)
        files = folder_files(storage, code.storage_prefix, "code dataset")
        if params.entrypoint not in files:
            raise WorkloadError(f"The code dataset has no {params.entrypoint}")
        resolved = {"_code_prefix": code.storage_prefix, "_code_files": files}
        if params.data_dataset_id is not None:
            data = db.get(Dataset, params.data_dataset_id)
            data_files = folder_files(storage, data.storage_prefix, "data dataset")
            resolved |= {"_data_prefix": data.storage_prefix, "_data_files": data_files}
        return resolved

    def requirements(self, params: PytorchDdpParams) -> Requirements:
        return Requirements(
            gpu=True,
            gpu_count=params.gpus_per_node,
            min_gpu_memory_mb=params.min_gpu_memory_mb,
            cpu_cores=params.cpu_cores,
            ram_mb=params.ram_mb,
            accelerator_vendor=params.accelerator_vendor,
            accelerator_models=tuple(params.accelerator_models),
            preferred_accelerator_models=tuple(params.preferred_accelerator_models),
        )

    def plan(self, params: PytorchDdpParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={"node": rank}) for rank in range(params.nodes)])]

    @staticmethod
    def output_prefix(job) -> str:
        return dataset_prefix(job)

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: PytorchDdpParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        rank = ctx.task.rank
        master = next((peer.server for peer in ctx.peers if peer.task.rank == 0), None)
        port = master_port(ctx.job.id)
        multi_node = params.nodes > 1
        if multi_node and not (master and master.address):
            raise WorkloadError("The master node of the gang has no address")
        command = [
            "torchrun",
            f"--nnodes={params.nodes}",
            f"--nproc_per_node={params.gpus_per_node}",
            "--rdzv-backend=c10d",
            f"--rdzv-endpoint={master.address if multi_node else '127.0.0.1'}:{port}",
            f"--rdzv-id={ctx.job.id}",
            f"--max-restarts={params.max_restarts}",
            f"{CODE_DIR}/{params.entrypoint}",
            *params.args,
        ]
        inputs = folder_inputs(ctx.storage, stored["_code_prefix"], stored["_code_files"], CODE_DIR)
        if "_data_files" in stored:
            inputs += folder_inputs(ctx.storage, stored["_data_prefix"], stored["_data_files"], DATA_DIR)
        inputs += resume_inputs(ctx.storage, self.output_prefix(ctx.job))
        # rank 0 writes the job's output; the other ranks' files are kept apart, per rank
        prefix = self.output_prefix(ctx.job) + ("" if rank == 0 else f"ranks/{rank}/")
        outputs = upload_outputs(ctx.storage, prefix)
        if rank == 0:
            outputs["sync_dirs"] = [CHECKPOINTS]  # uploaded while the attempt runs, not only at its end
        return Assignment(
            image=get_settings().inference_image,
            command=command,
            env={
                **OFFLINE_ENV,
                "XGPU_NODE_RANK": str(rank),
                "XGPU_CODE_DIR": CODE_DIR,
                "XGPU_DATA_DIR": DATA_DIR,
                "XGPU_OUTPUT_DIR": WORK_OUT,
                "XGPU_CHECKPOINT_DIR": f"{WORK_OUT}/{CHECKPOINTS}",
                "XGPU_RESUME_DIR": RESUME_DIR,
            },
            inputs=inputs,
            outputs=outputs,
            progress=permille_progress(),
            network={"mode": "site", "ports": [port]} if multi_node else None,
        )

    def finalize(self, db, storage, job) -> dict:
        params: PytorchDdpParams = self.parse(job.params)
        prefix = self.output_prefix(job)
        files = len(storage.list(prefix))
        dataset = register_dataset(
            db,
            job,
            name=params.name or f"training {job.id[:8]}",
            description=f"pytorch-ddp {params.entrypoint} on {params.nodes}x{params.gpus_per_node} GPUs, "
            f"code dataset {params.code_dataset_id}",
            file_count=files,
        )
        return {
            "path": prefix,
            "dataset_id": dataset.id,
            "files": files,
            "metrics": stored_metrics(storage, prefix + METRICS_FILE),
        }


register(PytorchDdp())
