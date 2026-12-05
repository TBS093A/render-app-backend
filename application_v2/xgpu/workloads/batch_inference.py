"""Batch inference over a dataset: an AI model of the catalog applied to every file.

The model (a Hugging Face snapshot uploaded as an AI model: config.json, weights, tokenizer) and
the files of a sealed dataset are frozen at submission. Files 0..n-1 are split into chunks; each
chunk is a task running ``inference_scripts/batch.py`` with ``transformers.pipeline`` in
``XGPU_INFERENCE_IMAGE``:

    python -c "ARGS = {...}; <script>"     model in /work/in/model/, files in /work/in/items/

Kinds of inference (``task``) and the files they read:

    embeddings      text (txt, md, json, csv, html)  -> {"embedding": [...]} (mean-pooled, L2-normalised)
    transcription   audio (wav, mp3, flac, ogg, m4a) -> {"text": ...}         (e.g. Whisper)
    ocr             images                            -> {"text": ...}         (e.g. TrOCR)
    caption         images                            -> {"text": ...}         (e.g. BLIP)
    classification  images                            -> {"labels": [{label, score}]} (top_k)

Each chunk writes ``results/<start>_<end>.jsonl`` (one record per file: index, file name,
result). The output is registered as a sealed dataset of the job's owner, so the results can be
the input of another job. The model and the files are downloaded by the agent, so the container
needs no network.
"""

from __future__ import annotations

import enum
import json
from pathlib import Path

from pydantic import BaseModel, Field

from xgpu.authz.policy import AI_MODELS, can_read
from xgpu.catalog.models import AiModel, Dataset
from xgpu.config import get_settings
from xgpu.verification.records import compare_stored_records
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
    check_prefix,
    frame_progress,
    register,
    upload_outputs,
)
from xgpu.workloads.inputs import (
    dataset_files,
    dataset_inputs,
    folder_files,
    folder_inputs,
    local_path,
    readable_dataset,
)
from xgpu.workloads.outputs import dataset_prefix, register_dataset

SCRIPT = (Path(__file__).parent / "inference_scripts" / "batch.py").read_text()
MODEL_DIR = f"{WORK_IN}/model"
ITEMS_DIR = f"{WORK_IN}/items"

TEXT = frozenset({"txt", "md", "json", "csv", "html"})
AUDIO = frozenset({"wav", "mp3", "flac", "ogg", "m4a"})
IMAGES = frozenset({"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"})


class InferenceTask(str, enum.Enum):
    EMBEDDINGS = "embeddings"
    TRANSCRIPTION = "transcription"
    OCR = "ocr"
    CAPTION = "caption"
    CLASSIFICATION = "classification"


EXTENSIONS = {
    InferenceTask.EMBEDDINGS: TEXT,
    InferenceTask.TRANSCRIPTION: AUDIO,
    InferenceTask.OCR: IMAGES,
    InferenceTask.CAPTION: IMAGES,
    InferenceTask.CLASSIFICATION: IMAGES,
}


class InferenceDevice(str, enum.Enum):
    CUDA = "CUDA"
    CPU = "CPU"


class BatchInferenceParams(BaseModel):
    ai_model_id: int = Field(description="AI model of the catalog: a Hugging Face snapshot folder")
    dataset_id: int = Field(description="Sealed dataset whose files are the inputs")
    task: InferenceTask
    name: str | None = Field(default=None, max_length=200, description="Name of the result dataset")
    items_per_task: int = Field(default=100, ge=1, le=1_000)
    batch_size: int = Field(default=8, ge=1, le=256)
    top_k: int = Field(default=5, ge=1, le=100, description="classification: labels per file")
    max_chars: int = Field(default=20_000, ge=100, le=1_000_000, description="embeddings: text read per file")
    device: InferenceDevice = InferenceDevice.CUDA
    min_gpu_memory_mb: int = Field(default=0, ge=0)


# The file names of a chunk travel in the command line (one argument is at most 128 KiB on Linux):
# a chunk also ends when its names reach this size.
MAX_NAMES_BYTES = 48 * 1024


def results_file(start: int, end: int) -> str:
    return f"results/{start:06d}_{end:06d}.jsonl"


def file_name(prefix: str, key: str) -> str:
    return key[len(prefix) :]


def item_chunks(keys: list[str], prefix: str, size: int) -> list[tuple[int, int]]:
    """Inclusive (start, end) ranges over ``keys``: at most ``size`` files and MAX_NAMES_BYTES of
    names each (at least one file)."""
    chunks, start, names = [], 0, 0
    for index, key in enumerate(keys):
        length = len(file_name(prefix, key).encode()) + 64  # name plus the rest of its item
        if index > start and (index - start >= size or names + length > MAX_NAMES_BYTES):
            chunks.append((start, index - 1))
            start, names = index, 0
        names += length
    if keys:
        chunks.append((start, len(keys) - 1))
    return chunks


class BatchInference(Workload):
    name = "batch-inference"
    params_model = BatchInferenceParams
    description = (
        "Apply an AI model of the catalog to every file of a dataset: text embeddings, audio "
        "transcription, OCR, image captions or classification. The results become a dataset."
    )

    def validate(self, db, user, raw_params):
        params: BatchInferenceParams = super().validate(db, user, raw_params)
        model = db.get(AiModel, params.ai_model_id)
        if model is None:
            raise WorkloadError("AI model not found", status_code=404)
        if not can_read(db, user, model, AI_MODELS):
            raise WorkloadError("Not enough permissions for this AI model", status_code=403)
        readable_dataset(db, user, params.dataset_id)
        return params

    def resolve(self, db, params: BatchInferenceParams, storage) -> dict:
        model = db.get(AiModel, params.ai_model_id)
        dataset = db.get(Dataset, params.dataset_id)
        return {
            "_model_prefix": model.storage_prefix,
            "_model_files": folder_files(storage, model.storage_prefix, "AI model"),
            "_dataset_prefix": dataset.storage_prefix,
            "_inputs": dataset_files(storage, dataset, EXTENSIONS[params.task]),
        }

    def requirements(self, params: BatchInferenceParams) -> Requirements:
        return Requirements(gpu=params.device == InferenceDevice.CUDA, min_gpu_memory_mb=params.min_gpu_memory_mb)

    @staticmethod
    def chunks(params: BatchInferenceParams, stored: dict) -> list[tuple[int, int]]:
        return item_chunks(stored["_inputs"], stored["_dataset_prefix"], params.items_per_task)

    def plan(self, params: BatchInferenceParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={"start": s, "end": e})]) for s, e in self.chunks(params, resolved)]

    @staticmethod
    def output_prefix(job) -> str:
        return dataset_prefix(job)

    def script_args(self, params: BatchInferenceParams, keys: list[str], prefix: str, start: int, end: int) -> dict:
        return {
            "task": params.task.value,
            "device": params.device.value,
            "model": MODEL_DIR,
            "items": [
                {"index": index, "path": local_path(ITEMS_DIR, keys, index), "name": file_name(prefix, keys[index])}
                for index in range(start, end + 1)
            ],
            "out": f"{WORK_OUT}/{results_file(start, end)}",
            "batch_size": params.batch_size,
            "top_k": params.top_k,
            "max_chars": params.max_chars,
        }

    def build_command(self, args: dict) -> list[str]:
        return ["python", "-c", f"import json\nARGS = json.loads({json.dumps(args)!r})\n{SCRIPT}"]

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: BatchInferenceParams = self.parse(ctx.job.params)
        stored = ctx.job.params
        start, end = ctx.task.spec["start"], ctx.task.spec["end"]
        keys = stored["_inputs"]
        prefix = check_prefix(ctx.job, ctx.task) if ctx.task.is_check else self.output_prefix(ctx.job)
        return Assignment(
            image=get_settings().inference_image,
            command=self.build_command(self.script_args(params, keys, stored["_dataset_prefix"], start, end)),
            env={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"},
            inputs=folder_inputs(ctx.storage, stored["_model_prefix"], stored["_model_files"], MODEL_DIR)
            + dataset_inputs(ctx.storage, keys, range(start, end + 1), ITEMS_DIR),
            outputs=upload_outputs(ctx.storage, prefix),
            progress=frame_progress(r"Item:(\d+)", start, end),
        )

    # --- result verification: one random file of the chunk, inferred again elsewhere -----------

    def check_spec(self, params: BatchInferenceParams, spec: dict, rng) -> dict | None:
        index = rng.randint(spec["start"], spec["end"])
        return {"start": index, "end": index}

    def compare(self, storage, job, task, check) -> str | None:
        index = check.spec["start"]
        return compare_stored_records(
            storage,
            self.output_prefix(job) + results_file(task.spec["start"], task.spec["end"]),
            check_prefix(job, check) + results_file(index, index),
            index,
        )

    def finalize(self, db, job) -> dict:
        params: BatchInferenceParams = self.parse(job.params)
        files = len(job.params["_inputs"])
        chunks = len(self.chunks(params, job.params))
        dataset = register_dataset(
            db,
            job,
            name=params.name or f"{params.task.value} {job.id[:8]}",
            description=f"batch-inference {params.task.value}, AI model {params.ai_model_id}, "
            f"dataset {params.dataset_id}, {files} files",
            file_count=chunks,
        )
        return {
            "path": self.output_prefix(job),
            "dataset_id": dataset.id,
            "task": params.task.value,
            "files": files,
            "result_files": chunks,
        }


register(BatchInference())
