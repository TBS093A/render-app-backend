# WAN training on xgpu: DiLoCo-style low-communication training

Status: research note (stage 6). Nothing here is implemented yet; it says what would fit the
platform, what it would cost and how to try it.

## The problem

`pytorch-ddp` synchronises gradients after every step (all-reduce over NCCL). That needs a fast
network between the ranks, so a gang is placed on one site (an overlay on a LAN, `XGPU_ADDRESS`).
xgpu nodes are spread over many sites connected by the internet: tens of Mbit/s, tens of
milliseconds of latency, nodes that come and go. Plain data parallelism across sites would spend
nearly all its time waiting for the network.

## The idea (DiLoCo)

DiLoCo ("Distributed Low-Communication training", Douillard et al., Google DeepMind, 2023)
replaces the per-step synchronisation with rare averaging:

1. Every worker (here: a site) starts round `r` from the same global weights `θ_r`.
2. Each one trains alone for `H` inner steps (AdamW) on its own data shard, giving `θ_r^k`.
3. The pseudo-gradients `Δ_k = θ_r - θ_r^k` are averaged: `Δ = mean_k Δ_k`.
4. An outer optimiser (SGD with Nesterov momentum in the paper) applies `Δ`: `θ_{r+1}`.

With `H` in the hundreds, the paper reports quality close to fully synchronous training while
communicating hundreds of times less: one exchange of the weights per round, not per step.
Follow-up work went further:
- open re-implementations trained models of billions of parameters across continents
  (OpenDiLoCo, Prime Intellect's INTELLECT-1);
- the pseudo-gradients were quantised;
- "Streaming DiLoCo" synchronises fragments of the model at different times and overlaps the
  exchange with computation, so no round waits for the whole model.

## How it maps onto xgpu

The platform already has most of the pieces. A round is a natural unit of scheduling:

| DiLoCo | xgpu |
| --- | --- |
| worker (inner loop) | one gang on one site: `pytorch-ddp` (DDP/FSDP inside the site) or a single node |
| global weights `θ_r` | a file in object storage, downloaded as an input (like `XGPU_RESUME_DIR`) |
| pseudo-gradient `Δ_k` | an output file of the worker's task (uploaded by the agent) |
| outer step | a small CPU task (or the backend) that reads every `Δ_k`, applies the outer optimiser and writes `θ_{r+1}` and the momentum |
| rounds | consecutive task groups of one job, created by the reconciler (like sweep trials) |

The sketch of a `diloco` workload:
- **Params:** the code dataset and entrypoint (as `pytorch-ddp`), `workers` (sites), `nodes`
  per worker, `inner_steps` (`H`), `rounds`, `outer_lr`, `outer_momentum`, the data dataset
  (sharded by worker index).
- **Round `r`:** `workers` independent groups (each a gang on its own site), all starting from
  `θ_r`. Each writes `delta.pt` and `metrics.json`. The script contract extends
  `examples/pytorch-ddp/xgpu_train.py` with `load_global()` and `save_delta()`.
- **Outer step:** when the round's groups end, a CPU task averages the deltas, keeps the
  Nesterov momentum in storage and writes `θ_{r+1}`; the reconciler then plans round `r+1`.
  Nothing holds a connection between sites: everything goes through object storage, so nodes
  behind NAT work as they do today.
- **Stragglers and churn:** a round closes when a quorum of workers finished, or at a deadline.
  Late or lost workers are left out of that average (DiLoCo tolerates a varying number of
  workers), so one slow site does not stall the job.

## Costs

Per round each worker downloads and uploads the full weights (fp32: 4 bytes per parameter;
bf16 or 8-bit pseudo-gradients cut that 2-4x). For a 1B-parameter model in bf16:
- each transfer is about 2 GB;
- on a 100 Mbit/s uplink that is about 3 minutes;
- with `H` = 500 steps of a few seconds each (20-40 minutes), the exchange is under 10% of a
  round.

Object storage carries `2 × workers × model size` per round, so MinIO bandwidth (or a CDN in
front of it) becomes the limit before the nodes do.

## Risks and open questions

- **Untrusted nodes (stage 3):** a worker can send a poisoned `Δ_k`. The result verification of
  other workloads (re-doing a sample elsewhere) does not apply to training. Candidate defences:
  robust aggregation (coordinate-wise median, trimmed mean), norm clipping of `Δ_k`, and spot
  re-running a worker's round on a trusted site and comparing the delta direction.
- **Heterogeneous sites:** an RTX 3060 site and an 8×H100 site do very different amounts of work
  in `H` steps. Options: time-based inner loops (train for `T` minutes), weighting `Δ_k` by the
  tokens seen, per-site batch sizes.
- **Optimiser state:** the inner AdamW state is per worker. Keeping it across rounds needs a
  sticky site per worker, or it restarts each round, which costs some quality. The outer
  momentum lives with the job.
- **Data:** sharding a dataset by worker index is easy; deduplication and ordering across
  rounds are the training script's job.

## How to try it

1. **Single machine, no platform:** take `examples/pytorch-ddp/train_ddp.py` and simulate `K`
   workers as processes. Compare DiLoCo (`H` = 50, 100, 500) with synchronous DDP on the same
   token budget, and measure eval loss and bytes communicated.
2. **On xgpu without new backend code:**
   - a sweep or pipeline whose steps are rounds (`container-batch` replicas as workers);
   - an outer step as a `container-batch` task reading the previous round's dataset;
   - this proves the storage path and the costs above.
3. **A `diloco` workload** with rounds planned by the reconciler, a quorum and deadline per
   round, and robust aggregation, once step 2 shows the numbers hold.

## References

- A. Douillard et al., "DiLoCo: Distributed Low-Communication Training of Language Models",
  2023 (arXiv:2311.08105).
- S. Jaghouar, J. M. Ong, J. Hagemann, "OpenDiLoCo: An Open-Source Framework for Globally
  Distributed Low-Communication Training", 2024.
- A. Douillard et al., "Streaming DiLoCo with overlapping communication", 2025.
