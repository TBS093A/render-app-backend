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

import json
import logging
import math
from pathlib import Path

from pydantic import Field

from xgpu.catalog.models import AiModel, Dataset
from xgpu.workloads.ai import AiModelParams, AiModelWorkload
from xgpu.workloads.base import WORK_IN, WORK_OUT, GroupSpec, TaskSpec, WorkloadError, frame_progress, register
from xgpu.workloads.inputs import dataset_files, dataset_inputs, readable_dataset

logger = logging.getLogger(__name__)

ITEMS_DIR = f"{WORK_IN}/items"
TRAINING_FILES = frozenset({"txt", "md", "jsonl", "json"})
METRICS_FILE = "metrics.json"
MAX_METRICS_BYTES = 64 * 1024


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


class LoraFinetune(AiModelWorkload):
    name = "lora-finetune"
    params_model = LoraFinetuneParams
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
        return {
            "items": ITEMS_DIR,
            "out": WORK_OUT,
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
                }
            ),
        }

    def item_inputs(self, ctx, start: int, end: int) -> list[dict[str, str]]:
        return dataset_inputs(ctx.storage, ctx.job.params["_inputs"], range(start, end + 1), ITEMS_DIR)

    def progress(self, start: int, end: int) -> dict:
        return frame_progress(r"Progress:(\d+)", 0, 1000)  # per mille of the training steps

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


def stored_metrics(storage, key: str) -> dict[str, float]:
    """The numbers of the metrics.json the script wrote (written by the node: untrusted, may be
    missing); {} when it cannot be read."""
    try:
        metrics = json.loads(storage.read(key, MAX_METRICS_BYTES))
    except Exception:  # missing, too large or not JSON: the job still produced its model
        logger.warning("Could not read the training metrics %s", key, exc_info=True)
        return {}
    if not isinstance(metrics, dict):
        return {}
    return {
        str(name): value
        for name, value in metrics.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)
    }


register(LoraFinetune())
