"""LoRA fine-tuning: a causal language model of the AI catalog trained on a dataset of texts.

The base model (a Hugging Face snapshot uploaded as an AI model) and the training files of a
sealed dataset are frozen at submission. One task runs ``inference_scripts/finetune.py``
(transformers ``Trainer`` + ``peft``) in ``XGPU_INFERENCE_IMAGE`` (see ``workloads/ai.py``):

    python -c "ARGS = {...}; <script>"     base model in /work/in/model/, files in /work/in/items/

Training files: ``.txt``/``.md`` (one example per file), ``.jsonl`` (an example per line) and
``.json`` (a list of examples); an example is ``{"text"}`` or ``{"prompt", "completion"}``. A
share of the examples (``eval_fraction``) is held out to compute ``eval_loss``.

The output folder is a new AI model of the job's owner: the LoRA adapter (or, with
``merge``, the base model with the adapter merged in, usable on its own by batch-inference)
plus ``metrics.json``. Its metrics are the job result (``metrics.eval_loss``,
``metrics.train_loss``), so a sweep can minimise them. Training is not verified by a re-run:
the result is not reproducible across GPUs bit for bit, and a re-run costs as much as the job.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import Field

from xgpu.catalog.models import AiModel, Dataset
from xgpu.workloads.ai import AiModelParams, AiModelWorkload
from xgpu.workloads.base import (
    WORK_IN,
    WORK_OUT,
    GroupSpec,
    TaskSpec,
    WorkloadError,
    permille_progress,
    register,
)
from xgpu.workloads.checkpoints import CheckpointPolicy
from xgpu.workloads.inputs import (
    CHECKPOINTS,
    RESUME_DIR,
    dataset_files,
    dataset_inputs,
    readable_dataset,
    resume_inputs,
)
from xgpu.workloads.outputs import METRICS_FILE, stored_metrics

ITEMS_DIR = f"{WORK_IN}/items"
TRAINING_FILES = frozenset({"txt", "md", "jsonl", "json"})

class LoraFinetuneParams(AiModelParams):
    dataset_id: int = Field(description="Sealed dataset of training texts (.txt, .md, .jsonl, .json)")
    epochs: float = Field(default=1.0, gt=0, le=100)
    learning_rate: float = Field(default=2e-4, gt=0, le=1)
    batch_size: int = Field(default=4, ge=1, le=256)
    gradient_accumulation: int = Field(default=1, ge=1, le=256)
    max_length: int = Field(default=512, ge=16, le=32_768, description="Tokens per example (longer ones are cut)")
    eval_fraction: float = Field(default=0.1, ge=0, lt=1, description="Share of examples held out for eval_loss")
    seed: int = Field(default=0, ge=0)
    lora_r: int = Field(default=8, ge=1, le=512)
    lora_alpha: int = Field(default=16, ge=1, le=1024)
    lora_dropout: float = Field(default=0.05, ge=0, lt=1)
    target_modules: list[str] | None = Field(
        default=None, max_length=64, description="Modules to adapt; empty: peft's default for the model type"
    )
    load_in_4bit: bool = Field(default=False, description="QLoRA: the base model quantised to 4 bits (CUDA only)")
    merge: bool = Field(default=False, description="Save the base model with the adapter merged in")
    checkpoint_every_steps: int = Field(
        default=50,
        ge=0,
        le=100_000,
        description="Save a durable checkpoint every N steps (0 saves at each epoch boundary)",
    )
    checkpoint_keep_last: int = Field(
        default=2, ge=1, le=20, description="Retention limit for recent committed checkpoint generations"
    )
    checkpoint_keep_best_metric: str | None = Field(
        default=None,
        max_length=64,
        description="Optional eval metric to retain best checkpoint (e.g. eval_loss)",
    )
    resume_from_checkpoint: bool = Field(
        default=True,
        description="Automatically resume from the latest committed checkpoint generation on retry/preemption",
    )

    def checkpoint_policy(self) -> CheckpointPolicy:
        return CheckpointPolicy(
            save_every_steps=self.checkpoint_every_steps,
            keep_last=self.checkpoint_keep_last,
            keep_best_metric=self.checkpoint_keep_best_metric,
            resume_from_latest=self.resume_from_checkpoint,
        )

class LoraFinetune(AiModelWorkload):
    name = "lora-finetune"
    params_model = LoraFinetuneParams
    checkpoint_grace_seconds = 60
    description = (
        "Fine-tune a language model of the AI catalog with LoRA on a dataset of texts. The adapter "
        "(or the merged model) becomes a new AI model; its eval loss is the job result."
    )
    script = (Path(__file__).parent / "inference_scripts" / "finetune.py").read_text()

    def validate(self, db, user, raw_params):
        params: LoraFinetuneParams = super().validate(db, user, raw_params)
        if params.load_in_4bit and params.device.value != "CUDA":
            raise WorkloadError("load_in_4bit needs device CUDA")
        if params.load_in_4bit and params.merge:
            raise WorkloadError("A 4-bit base model cannot be merged: train without load_in_4bit to merge")
        readable_dataset(db, user, params.dataset_id)
        return params

    def resolve(self, db, params: LoraFinetuneParams, storage) -> dict:
        dataset = db.get(Dataset, params.dataset_id)
        return {**super().resolve(db, params, storage), "_inputs": dataset_files(storage, dataset, TRAINING_FILES)}

    def plan(self, params: LoraFinetuneParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={"start": 0, "end": len(resolved["_inputs"]) - 1})])]

    @staticmethod
    def output_prefix(job) -> str:
        """The trained model is an AI model folder of the job's owner."""
        return f"{job.user_id}/ai_models/jobs/{job.id}/"

    def script_args(self, params: LoraFinetuneParams, stored: dict, start: int, end: int) -> dict:
        policy = params.checkpoint_policy()
        return {
            "items": ITEMS_DIR,
            "out": WORK_OUT,
            "resume_dir": RESUME_DIR,
            "checkpoint_policy": policy.to_dict(),
            **params.model_dump(
                include={
                    "epochs",
                    "learning_rate",
                    "batch_size",
                    "gradient_accumulation",
                    "max_length",
                    "eval_fraction",
                    "seed",
                    "lora_r",
                    "lora_alpha",
                    "lora_dropout",
                    "target_modules",
                    "load_in_4bit",
                    "merge",
                    "checkpoint_every_steps",
                    "checkpoint_keep_last",
                    "checkpoint_keep_best_metric",
                    "resume_from_checkpoint",
                }
            ),
        }

    def output_sync_dirs(self, params: LoraFinetuneParams) -> list[str]:
        return [CHECKPOINTS]

    def item_inputs(self, ctx, start: int, end: int) -> list[dict[str, str]]:
        params: LoraFinetuneParams = self.parse(ctx.job.params)
        items = dataset_inputs(ctx.storage, ctx.job.params["_inputs"], range(start, end + 1), ITEMS_DIR)
        if params.resume_from_checkpoint and not ctx.task.is_check:
            items += resume_inputs(ctx.storage, self.output_prefix(ctx.job))
        return items

    def progress(self, start: int, end: int) -> dict:
        return permille_progress()

    def check_spec(self, params, spec: dict, rng) -> dict | None:
        return None

    def finalize(self, db, storage, job) -> dict:
        params: LoraFinetuneParams = self.parse(job.params)
        prefix = self.output_prefix(job)
        model = AiModel(user_id=job.user_id, name=params.name or f"lora {job.id[:8]}", path=prefix)
        db.add(model)
        db.flush()
        return {
            "path": prefix,
            "ai_model_id": model.id,
            "base_ai_model_id": params.ai_model_id,
            "merged": params.merge,
            "metrics": stored_metrics(storage, prefix + METRICS_FILE),
        }


register(LoraFinetune())
