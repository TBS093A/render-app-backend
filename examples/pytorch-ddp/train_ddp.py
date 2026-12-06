"""DDP example for pytorch-ddp: a small regression model on synthetic (or XGPU_DATA_DIR) data.

    args: [--steps N] [--lr X] [--checkpoint-every N]

Resumes from the newest checkpoint, so a restarted gang (lost node) or a restarted worker group
(``max_restarts``) continues where it stopped. Writes model.pt and metrics.json (eval_loss).
"""

from __future__ import annotations

import argparse

import torch
import torch.distributed as dist
from torch.nn.parallel import DistributedDataParallel

import xgpu_train

parser = argparse.ArgumentParser()
parser.add_argument("--steps", type=int, default=200)
parser.add_argument("--lr", type=float, default=0.05)
parser.add_argument("--checkpoint-every", type=int, default=50)
args = parser.parse_args()

device = xgpu_train.init()
rank, world = dist.get_rank(), dist.get_world_size()

# y = x . w_true + noise; every rank draws its own shard of each batch
torch.manual_seed(0)
w_true = torch.randn(16, 1)
model = torch.nn.Linear(16, 1).to(device)
ddp = DistributedDataParallel(model, device_ids=[device.index] if device.type == "cuda" else None)
optimizer = torch.optim.SGD(ddp.parameters(), lr=args.lr)

start = 0
state = xgpu_train.resume(device)
if state is not None:
    model.load_state_dict(state["model"])
    optimizer.load_state_dict(state["optimizer"])
    start = state["step"]
    if xgpu_train.writes_output():
        print(f"resumed at step {start}", flush=True)


def batch(step: int) -> tuple[torch.Tensor, torch.Tensor]:
    generator = torch.Generator().manual_seed(step * world + rank)
    x = torch.randn(64, 16, generator=generator)
    return x.to(device), (x @ w_true + 0.01 * torch.randn(64, 1, generator=generator)).to(device)


for step in range(start, args.steps):
    x, y = batch(step)
    loss = torch.nn.functional.mse_loss(ddp(x), y)
    optimizer.zero_grad()
    loss.backward()  # gradients are averaged over every rank here
    optimizer.step()
    if (step + 1) % args.checkpoint_every == 0:
        xgpu_train.save_checkpoint({"model": model.state_dict(), "optimizer": optimizer.state_dict(), "step": step + 1})
    xgpu_train.report(step + 1, args.steps)

with torch.no_grad():
    x, y = batch(10**6)
    eval_loss = torch.nn.functional.mse_loss(model(x), y)
    dist.all_reduce(eval_loss)
xgpu_train.finish(
    {"eval_loss": eval_loss.item() / world, "steps": args.steps, "world_size": world},
    {"model.pt": model.state_dict()},
)
