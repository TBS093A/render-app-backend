"""Batch inference over a dataset: an AI model of the catalog applied to every file.

The model (a Hugging Face snapshot uploaded as an AI model: config.json, weights, tokenizer) and
the files of a sealed dataset are frozen at submission. Files 0..n-1 are split into chunks; each
chunk is a task running ``inference_scripts/batch.py`` with ``transformers.pipeline`` in
``XGPU_INFERENCE_IMAGE`` (see ``workloads/ai.py``):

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
from pathlib import Path

from pydantic import Field

from xgpu.catalog.models import Dataset
from xgpu.verification.records import compare_stored_records
from xgpu.workloads.ai import AiModelParams, AiModelWorkload
from xgpu.workloads.base import WORK_IN, WORK_OUT, GroupSpec, TaskSpec, check_prefix, register
from xgpu.workloads.inputs import dataset_files, dataset_inputs, local_path, readable_dataset
from xgpu.workloads.outputs import register_dataset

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


class BatchInferenceParams(AiModelParams):
    dataset_id: int = Field(description="Sealed dataset whose files are the inputs")
    task: InferenceTask
    items_per_task: int = Field(default=100, ge=1, le=1_000)
    batch_size: int = Field(default=8, ge=1, le=256)
    top_k: int = Field(default=5, ge=1, le=100, description="classification: labels per file")
    max_chars: int = Field(default=20_000, ge=100, le=1_000_000, description="embeddings: text read per file")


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


class BatchInference(AiModelWorkload):
    name = "batch-inference"
    params_model = BatchInferenceParams
    description = (
        "Apply an AI model of the catalog to every file of a dataset: text embeddings, audio "
        "transcription, OCR, image captions or classification. The results become a dataset."
    )
    script = (Path(__file__).parent / "inference_scripts" / "batch.py").read_text()

    def validate(self, db, user, raw_params):
        params: BatchInferenceParams = super().validate(db, user, raw_params)
        readable_dataset(db, user, params.dataset_id)
        return params

    def resolve(self, db, params: BatchInferenceParams, storage) -> dict:
        dataset = db.get(Dataset, params.dataset_id)
        return {
            **super().resolve(db, params, storage),
            "_dataset_prefix": dataset.storage_prefix,
            "_inputs": dataset_files(storage, dataset, EXTENSIONS[params.task]),
        }

    @staticmethod
    def chunks(params: BatchInferenceParams, stored: dict) -> list[tuple[int, int]]:
        return item_chunks(stored["_inputs"], stored["_dataset_prefix"], params.items_per_task)

    def plan(self, params: BatchInferenceParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={"start": s, "end": e})]) for s, e in self.chunks(params, resolved)]

    def script_args(self, params: BatchInferenceParams, stored: dict, start: int, end: int) -> dict:
        keys, prefix = stored["_inputs"], stored["_dataset_prefix"]
        return {
            "task": params.task.value,
            "items": [
                {"index": index, "path": local_path(ITEMS_DIR, keys, index), "name": file_name(prefix, keys[index])}
                for index in range(start, end + 1)
            ],
            "out": f"{WORK_OUT}/{results_file(start, end)}",
            "batch_size": params.batch_size,
            "top_k": params.top_k,
            "max_chars": params.max_chars,
        }

    def item_inputs(self, ctx, start: int, end: int) -> list[dict[str, str]]:
        return dataset_inputs(ctx.storage, ctx.job.params["_inputs"], range(start, end + 1), ITEMS_DIR)

    # --- result verification: one random file of the chunk, inferred again elsewhere -----------

    def compare(self, storage, job, task, check) -> str | None:
        from xgpu.workloads.outputs import resolve_task_output_key

        index = check.spec["start"]
        original_key = resolve_task_output_key(
            storage, self.output_prefix(job), task, results_file(task.spec["start"], task.spec["end"])
        )
        return compare_stored_records(
            storage,
            original_key,
            check_prefix(job, check) + results_file(index, index),
            index,
        )

    def finalize(self, db, storage, job) -> dict:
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
