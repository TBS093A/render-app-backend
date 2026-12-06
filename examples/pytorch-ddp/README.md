# pytorch-ddp examples

Training code for the `pytorch-ddp` workload. Upload this folder as a dataset, seal it, and submit
a job with `code_dataset_id` set to it:

```json
{"workload_type": "pytorch-ddp",
 "params": {"code_dataset_id": 12, "entrypoint": "train_ddp.py", "nodes": 2, "gpus_per_node": 1,
            "max_restarts": 1, "args": ["--steps", "2000"]}}
```

- `xgpu_train.py`: the contract with xgpu, used by both scripts:
  - process group (NCCL on GPUs, gloo on CPUs);
  - only local rank 0 of node 0 (`XGPU_NODE_RANK=0`) writes files, because its agent uploads them;
  - checkpoints are written atomically to `XGPU_CHECKPOINT_DIR`, which is uploaded while training;
  - resume from the attempt's own checkpoint or from `XGPU_RESUME_DIR`;
  - `Progress:<per mille>` and `metrics.json`, which becomes the job result.
- `train_ddp.py`: DistributedDataParallel; runs on GPUs or CPUs.
- `train_fsdp.py`: FullyShardedDataParallel, sharded parameters, CUDA only. Checkpoints are full
  state dicts, so they resume on any world size.

Checked on CPUs: two nodes × two processes as two containers of `xgpu-inference:3` on one docker
network, with the backend's torchrun command (c10d rendezvous). Both scripts converge, only node 0
writes, and a run started with an earlier `last.pt` in the resume directory continues from its
step.
