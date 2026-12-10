"""Versioned Training Recipes & CUDA/Framework Compatibility Matrix (Stage T1: X03).

Design invariants (per X03):
- Official training recipes (LoRA/QLoRA, FSDP Full Fine-Tune, DeepSpeed ZeRO-3, DPO alignment) are
  versioned, immutable workload blueprints — zero special-case ``if`` branches added to the scheduler.
- Every recipe declares hardware requirements (min GPUs, VRAM, interconnect), checkpoint/resume
  contract, supported CUDA/PyTorch/framework combinations, and a minimal reproducible example.
- Unsupported CUDA/framework/hardware combinations are rejected cleanly before job submission.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class EnvironmentSpec:
    framework: str  # e.g. "pytorch"
    framework_version: str  # e.g. "2.4"
    cuda_version: str  # e.g. "12.4"
    python_version: str = "3.11"


@dataclass(frozen=True)
class TrainingRecipe:
    recipe_id: str
    version: str
    strategy: str  # "lora" | "fsdp" | "deepspeed_zero3" | "dpo"
    workload_type: str
    min_gpus: int
    min_vram_mb_per_gpu: int
    supports_checkpoint_resume: bool
    allowed_environments: tuple[EnvironmentSpec, ...]
    image_ref: str
    minimal_example_params: dict[str, Any]

    def validate(self, *, env: EnvironmentSpec, gpu_count: int, vram_mb_per_gpu: int) -> None:
        if gpu_count < self.min_gpus:
            raise ValueError(
                f"Recipe {self.recipe_id}@{self.version} requires at least {self.min_gpus} GPUs, got {gpu_count}"
            )
        if vram_mb_per_gpu < self.min_vram_mb_per_gpu:
            raise ValueError(
                f"Recipe {self.recipe_id}@{self.version} requires >= {self.min_vram_mb_per_gpu} MiB VRAM/GPU, "
                f"got {vram_mb_per_gpu}"
            )
        if env not in self.allowed_environments:
            supported = [f"{e.framework}=={e.framework_version}/cuda-{e.cuda_version}" for e in self.allowed_environments]
            raise ValueError(
                f"Unsupported environment {env.framework}=={env.framework_version}/cuda-{env.cuda_version} "
                f"for recipe {self.recipe_id}@{self.version}; supported: {supported}"
            )

    def build_job_spec(
        self,
        *,
        env: EnvironmentSpec,
        gpu_count: int,
        vram_mb_per_gpu: int,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.validate(env=env, gpu_count=gpu_count, vram_mb_per_gpu=vram_mb_per_gpu)
        params = dict(self.minimal_example_params)
        if overrides:
            params.update(overrides)
        params["recipe_ref"] = f"{self.recipe_id}@{self.version}"
        params["image"] = self.image_ref
        params["checkpoint_resume_enabled"] = self.supports_checkpoint_resume
        return {
            "schema_version": "xgpu/v1",
            "workload_type": self.workload_type,
            "params": params,
            "placement": {
                "gpu_count": gpu_count,
                "min_gpu_memory_mb": self.min_vram_mb_per_gpu,
            },
        }


_PYTORCH_24_CUDA_124 = EnvironmentSpec("pytorch", "2.4", "12.4", "3.11")
_PYTORCH_25_CUDA_124 = EnvironmentSpec("pytorch", "2.5", "12.4", "3.12")

BUILTIN_RECIPES: dict[tuple[str, str], TrainingRecipe] = {
    (r.recipe_id, r.version): r
    for r in (
        TrainingRecipe(
            recipe_id="lora-sft",
            version="1.0.0",
            strategy="lora",
            workload_type="lora-finetune",
            min_gpus=1,
            min_vram_mb_per_gpu=16384,
            supports_checkpoint_resume=True,
            allowed_environments=(_PYTORCH_24_CUDA_124, _PYTORCH_25_CUDA_124),
            image_ref="ghcr.io/tbs093a/xgpu-train-lora:1.0.0",
            minimal_example_params={
                "base_model": "tiny-llama-1b",
                "lora_rank": 16,
                "max_steps": 50,
                "seed": 42,
            },
        ),
        TrainingRecipe(
            recipe_id="fsdp-full-finetune",
            version="1.0.0",
            strategy="fsdp",
            workload_type="pytorch-ddp",
            min_gpus=2,
            min_vram_mb_per_gpu=24576,
            supports_checkpoint_resume=True,
            allowed_environments=(_PYTORCH_24_CUDA_124, _PYTORCH_25_CUDA_124),
            image_ref="ghcr.io/tbs093a/xgpu-train-fsdp:1.0.0",
            minimal_example_params={
                "sharding_strategy": "FULL_SHARD",
                "mixed_precision": "bf16",
                "max_steps": 100,
                "seed": 42,
            },
        ),
        TrainingRecipe(
            recipe_id="deepspeed-zero3",
            version="1.0.0",
            strategy="deepspeed_zero3",
            workload_type="pytorch-ddp",
            min_gpus=2,
            min_vram_mb_per_gpu=40960,
            supports_checkpoint_resume=True,
            allowed_environments=(_PYTORCH_24_CUDA_124,),
            image_ref="ghcr.io/tbs093a/xgpu-train-deepspeed:1.0.0",
            minimal_example_params={
                "zero_stage": 3,
                "offload_optimizer": True,
                "max_steps": 100,
                "seed": 42,
            },
        ),
        TrainingRecipe(
            recipe_id="dpo-alignment",
            version="1.0.0",
            strategy="dpo",
            workload_type="pytorch-ddp",
            min_gpus=1,
            min_vram_mb_per_gpu=24576,
            supports_checkpoint_resume=True,
            allowed_environments=(_PYTORCH_24_CUDA_124, _PYTORCH_25_CUDA_124),
            image_ref="ghcr.io/tbs093a/xgpu-train-dpo:1.0.0",
            minimal_example_params={
                "beta": 0.1,
                "reference_free": False,
                "max_steps": 50,
                "seed": 42,
            },
        ),
    )
}


def get_recipe(recipe_id: str, version: str) -> TrainingRecipe:
    recipe = BUILTIN_RECIPES.get((recipe_id, version))
    if recipe is None:
        raise KeyError(f"Unknown training recipe {recipe_id}@{version}")
    return recipe


def list_recipes() -> list[TrainingRecipe]:
    return list(BUILTIN_RECIPES.values())
