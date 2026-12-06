"""FSDP example for pytorch-ddp: the same regression as train_ddp.py with the model sharded.

    args: [--steps N] [--lr X] [--checkpoint-every N]

FSDP shards parameters, gradients and optimizer state between the ranks, so models larger than
one GPU fit. Checkpoints gather the full state (FULL_STATE_DICT), the simplest format
to resume from on any number of ranks. CUDA only: FSDP needs an accelerator.
"""

from __future__ import annotations

import argparse

import torch
import torch.distributed as dist
from torch.distributed.fsdp import FullStateDictConfig, FullyShardedDataParallel, StateDictType

import xgpu_train

parser = argparse.ArgumentParser()
parser.add_argument("--steps", type=int, default=200)
parser.add_argument("--lr", type=float, default=0.05)
parser.add_argument("--checkpoint-every", type=int, default=50)
args = parser.parse_args()

device = xgpu_train.init()
rank, world = dist.get_rank(), dist.get_world_size()

torch.manual_seed(0)
w_true = torch.randn(16, 1)
model = torch.nn.Sequential(torch.nn.Linear(16, 64), torch.nn.ReLU(), torch.nn.Linear(64, 1))

start = 0
state = xgpu_train.resume(torch.device("cpu"))
if state is not None:
    model.load_state_dict(state["model"])  # full weights, before sharding
    start = state["step"]

fsdp = FullyShardedDataParallel(model, device_id=device if device.type == "cuda" else None)
optimizer = torch.optim.SGD(fsdp.parameters(), lr=args.lr)
# every rank gets the full weights: the writing process (node 0) need not be torch rank 0
full = FullStateDictConfig(offload_to_cpu=True, rank0_only=False)


def full_weights() -> dict:
    with FullyShardedDataParallel.state_dict_type(fsdp, StateDictType.FULL_STATE_DICT, full):
        return fsdp.state_dict()  # collective: every rank calls it


def batch(step: int) -> tuple[torch.Tensor, torch.Tensor]:
    generator = torch.Generator().manual_seed(step * world + rank)
    x = torch.randn(64, 16, generator=generator)
    return x.to(device), (x @ w_true).to(device)


for step in range(start, args.steps):
    x, y = batch(step)
    loss = torch.nn.functional.mse_loss(fsdp(x), y)
    optimizer.zero_grad()
    loss.backward()
    optimizer.step()
    if (step + 1) % args.checkpoint_every == 0:
        weights = full_weights()
        xgpu_train.save_checkpoint({"model": weights, "step": step + 1})  # optimizer restarts fresh
    xgpu_train.report(step + 1, args.steps)

with torch.no_grad():
    x, y = batch(10**6)
    eval_loss = torch.nn.functional.mse_loss(fsdp(x), y)
    dist.all_reduce(eval_loss)
weights = full_weights()
xgpu_train.finish({"eval_loss": eval_loss.item() / world, "steps": args.steps, "world_size": world}, {"model.pt": weights})
