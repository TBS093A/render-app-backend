"""Text-to-image generation: a diffusers pipeline of the AI catalog (Stable Diffusion, SDXL,
Flux, ...) renders images from prompts; the images become a dataset.

Image indices 0..images-1 are split into chunks; each chunk is a task running
``inference_scripts/generate.py`` in ``XGPU_INFERENCE_IMAGE`` (see ``workloads/ai.py``). Image
``index`` uses prompt ``index % len(prompts)`` and a seed drawn from (seed, index), with its
noise from a CPU generator: the same job gives the same images, and any image can be generated
again on another node (result verification compares one image per chunk, with a wider tolerance
than renders: diffusion in half precision drifts a little between GPU models).

Output under ``<user>/datasets/<job>/``: ``images/img_<index>.png`` and one
``metadata/<start>_<end>.jsonl`` per chunk (index, file, prompt, seed).
"""

from __future__ import annotations

import random
from pathlib import Path

from pydantic import Field, field_validator

from xgpu.verification.images import compare_stored_frames
from xgpu.workloads.ai import AiModelParams, AiModelWorkload
from xgpu.workloads.base import WORK_OUT, GroupSpec, TaskSpec, check_prefix, register
from xgpu.workloads.outputs import index_chunks, register_dataset

# The prompts travel in the command line (one argument is at most 128 KiB on Linux).
MAX_PROMPTS_BYTES = 32 * 1024
# Mean absolute difference allowed between two generations of the same image (0..1).
TOLERANCE = 0.06


class ImageGenerationParams(AiModelParams):
    prompts: list[str] = Field(
        min_length=1, max_length=100, description="Image n uses prompt n % len(prompts)"
    )
    negative_prompt: str | None = Field(default=None, max_length=2_000)
    images: int = Field(default=10, ge=1, le=100_000)
    images_per_task: int = Field(default=10, ge=1, le=500)
    seed: int = Field(default=0, ge=0, le=2**31 - 1, description="Same seed, model and prompts: the same images")
    width: int = Field(default=512, ge=64, le=2_048, multiple_of=8)
    height: int = Field(default=512, ge=64, le=2_048, multiple_of=8)
    steps: int = Field(default=30, ge=1, le=200)
    guidance_scale: float = Field(default=7.0, ge=0, le=30)

    @field_validator("prompts")
    @classmethod
    def _prompts(cls, prompts: list[str]) -> list[str]:
        prompts = [prompt.strip() for prompt in prompts]
        if not all(prompts):
            raise ValueError("prompts must not be empty")
        if sum(len(prompt.encode()) for prompt in prompts) > MAX_PROMPTS_BYTES:
            raise ValueError(f"prompts take at most {MAX_PROMPTS_BYTES // 1024} KiB together")
        return prompts


def image_seed(seed: int, index: int) -> int:
    """Seed of image ``index``: drawn from (seed, index) only."""
    return random.Random(f"xgpu:generation:{seed}:{index}").randrange(2**31)


def image_file(index: int) -> str:
    return f"images/img_{index:06d}.png"


class ImageGeneration(AiModelWorkload):
    name = "image-generation"
    params_model = ImageGenerationParams
    description = (
        "Generate images from text prompts with a diffusers model of the AI catalog (Stable "
        "Diffusion, SDXL, Flux). The images and their prompts and seeds become a dataset."
    )
    script = (Path(__file__).parent / "inference_scripts" / "generate.py").read_text()

    def plan(self, params: ImageGenerationParams, resolved=None) -> list[GroupSpec]:
        return [
            GroupSpec(tasks=[TaskSpec(spec={"start": s, "end": e})])
            for s, e in index_chunks(params.images, params.images_per_task)
        ]

    def script_args(self, params: ImageGenerationParams, stored: dict, start: int, end: int) -> dict:
        return {
            "prompts": params.prompts,
            "negative_prompt": params.negative_prompt,
            "width": params.width,
            "height": params.height,
            "steps": params.steps,
            "guidance_scale": params.guidance_scale,
            "items": [
                {"index": index, "prompt": index % len(params.prompts), "seed": image_seed(params.seed, index)}
                for index in range(start, end + 1)
            ],
            "out": WORK_OUT,
        }

    # --- result verification: one random image of the chunk, generated again elsewhere --------

    def compare(self, storage, job, task, check) -> str | None:
        from xgpu.workloads.outputs import resolve_task_output_key

        name = image_file(check.spec["start"])
        original_key = resolve_task_output_key(storage, self.output_prefix(job), task, name)
        return compare_stored_frames(storage, original_key, check_prefix(job, check) + name, tolerance=TOLERANCE)

    def finalize(self, db, storage, job) -> dict:
        params: ImageGenerationParams = self.parse(job.params)
        chunks = len(index_chunks(params.images, params.images_per_task))
        dataset = register_dataset(
            db,
            job,
            name=params.name or f"generated {job.id[:8]}",
            description=f"image-generation, AI model {params.ai_model_id}, seed {params.seed}, "
            f"{params.images} images of {len(params.prompts)} prompt(s)",
            file_count=params.images + chunks,
        )
        return {
            "path": self.output_prefix(job),
            "dataset_id": dataset.id,
            "images": params.images,
            "metadata_files": chunks,
            "seed": params.seed,
        }


register(ImageGeneration())
