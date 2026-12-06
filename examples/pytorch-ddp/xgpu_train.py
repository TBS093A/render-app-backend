"""What a pytorch-ddp training script needs from xgpu, in one small module next to it.

Copy this folder into a dataset, seal it and submit ``pytorch-ddp`` with ``code_dataset_id`` (and
``entrypoint`` train_ddp.py or train_fsdp.py). Everything here reads the environment xgpu sets:

    XGPU_NODE_RANK        this node's place in the gang (node 0 writes the job's output)
    XGPU_DATA_DIR         the data dataset, if the job has one
    XGPU_OUTPUT_DIR       node 0's files become the job's dataset
    XGPU_CHECKPOINT_DIR   uploaded while training runs (node 0)
    XGPU_RESUME_DIR       the checkpoints an earlier attempt uploaded (after a lost node)
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import torch
import torch.distributed as dist

CHECKPOINT = "last.pt"


def env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default))


def init() -> torch.device:
    """Joins the process group (NCCL on GPUs, gloo on CPUs) and picks this process's device."""
    if torch.cuda.is_available():
        local_rank = int(os.environ.get("LOCAL_RANK", "0"))
        torch.cuda.set_device(local_rank)
        dist.init_process_group("nccl")
        return torch.device("cuda", local_rank)
    dist.init_process_group("gloo")
    return torch.device("cpu")


def writes_output() -> bool:
    """Only one process writes files: local rank 0 on node 0 (whose agent uploads them)."""
    return os.environ.get("XGPU_NODE_RANK", "0") == "0" and os.environ.get("LOCAL_RANK", "0") == "0"


def resume(device: torch.device) -> dict | None:
    """The newest checkpoint: this attempt's own (a restart within the attempt), else the one an
    earlier attempt uploaded. Every rank loads it, so they all continue from the same step."""
    for directory in (env_path("XGPU_CHECKPOINT_DIR", "/work/out/checkpoints"), env_path("XGPU_RESUME_DIR", "/work/in/checkpoints")):
        path = directory / CHECKPOINT
        if path.is_file():
            return torch.load(path, map_location=device, weights_only=False)
    return None


def save_checkpoint(state: dict) -> None:
    """Written to a temporary name and renamed, so the agent never uploads half a file."""
    if not writes_output():
        return
    directory = env_path("XGPU_CHECKPOINT_DIR", "/work/out/checkpoints")
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / (CHECKPOINT + ".tmp")
    torch.save(state, partial)
    partial.replace(directory / CHECKPOINT)


def report(step: int, total: int) -> None:
    """``Progress:<per mille>``: the job's progress bar (node 0's log)."""
    if writes_output():
        print(f"Progress:{int(1000 * step / max(1, total))}", flush=True)


def finish(metrics: dict[str, float], files: dict[str, object] | None = None) -> None:
    """metrics.json becomes the job result (``metrics.*``, e.g. a sweep objective)."""
    if writes_output():
        output = env_path("XGPU_OUTPUT_DIR", "/work/out")
        output.mkdir(parents=True, exist_ok=True)
        for name, state in (files or {}).items():
            torch.save(state, output / name)
        (output / "metrics.json").write_text(json.dumps(metrics))
    dist.barrier()
    dist.destroy_process_group()
