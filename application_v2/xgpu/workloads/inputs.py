"""Catalog items as job inputs (datasets, 3D models), shared by every workload that reads one.

- ``readable_dataset`` (validate): the dataset exists, the user may read it and it is sealed,
- ``readable_model`` (validate): the same for a 3D model of the catalog, of the right file type,
- ``dataset_files`` (resolve): its file keys, filtered by extension, frozen in the job params,
- ``dataset_inputs`` (build_assignment): ``Assignment.inputs`` downloading some of those files,
- ``folder_files`` / ``folder_inputs``: the same for a folder whose file names matter (an AI
  model), downloaded under their own, checked names.

Sealed datasets never change, so the frozen keys stay valid for every attempt and check task.
"""

from __future__ import annotations

import posixpath
import random
import re

from xgpu.authz.policy import DATASETS, THREE_D_MODELS, can_read
from xgpu.catalog.models import Dataset, ThreeDModel
from xgpu.workloads.base import WORK_IN, WorkloadError

# Keys are stored in the job params: bounded so a job row stays small.
MAX_INPUT_FILES = 10_000


def readable_dataset(db, user, dataset_id: int) -> Dataset:
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        raise WorkloadError("Dataset not found", status_code=404)
    if not can_read(db, user, dataset, DATASETS):
        raise WorkloadError("Not enough permissions for this dataset", status_code=403)
    if not dataset.sealed:
        raise WorkloadError("Seal the dataset before using it as a job input")
    return dataset


def readable_model(db, user, model_id: int, extensions: frozenset[str], workload: str) -> ThreeDModel:
    """A 3D model of the catalog the user may read, with one of ``extensions``."""
    model = db.get(ThreeDModel, model_id)
    if model is None:
        raise WorkloadError("3D model not found", status_code=404)
    if not can_read(db, user, model, THREE_D_MODELS):
        raise WorkloadError("Not enough permissions for this 3D model", status_code=403)
    if (model.extension or "").lower().lstrip(".") not in extensions:
        wanted = " or ".join(f".{e}" for e in sorted(extensions))
        raise WorkloadError(f"{workload} needs a {wanted} model")
    return model


def extension(key: str) -> str:
    """Lower-case extension of ``key``, or "" when it is not plain alphanumeric (user data)."""
    suffix = posixpath.splitext(key)[1].lower().lstrip(".")
    return suffix if suffix.isascii() and suffix.isalnum() and len(suffix) <= 10 else ""


def dataset_files(storage, dataset: Dataset, extensions: frozenset[str] | None = None) -> list[str]:
    """Keys of the dataset's files (with one of ``extensions``), sorted; at least one.

    When the dataset has a published immutable ``DatasetVersion`` manifest (D01), verifies every
    file's SHA-256 digest before freezing the input keys so tampering is caught immediately.
    """
    if dataset.active_version and dataset.versions:
        from xgpu.catalog.versioning import ArtifactManifest

        active_ver = next((v for v in dataset.versions if v.version == dataset.active_version), None)
        if active_ver is not None:
            manifest = ArtifactManifest.from_dict(active_ver.manifest)
            mismatches = manifest.verify(storage)
            if mismatches:
                raise WorkloadError(
                    f"Dataset {dataset.name!r} v{active_ver.version} failed integrity check: {', '.join(mismatches[:5])}"
                )
            keys = [
                entry.key
                for entry in manifest.entries
                if extensions is None or extension(entry.key) in extensions
            ]
            if not keys:
                wanted = f" ({', '.join(sorted(extensions))})" if extensions else ""
                raise WorkloadError(f"Dataset {dataset.name!r} has no input files{wanted}")
            if len(keys) > MAX_INPUT_FILES:
                raise WorkloadError(
                    f"Dataset {dataset.name!r} has {len(keys)} files; a job takes at most {MAX_INPUT_FILES}"
                )
            return keys

    if dataset.job_id:
        from xgpu.workloads.outputs import read_published_manifest_by_ids

        published = read_published_manifest_by_ids(storage, dataset.user_id, dataset.job_id)
        if published and published["files"]:
            keys = sorted(
                entry["key"]
                for entry in published["files"]
                if extensions is None or extension(entry["key"]) in extensions
            )
            if not keys:
                wanted = f" ({', '.join(sorted(extensions))})" if extensions else ""
                raise WorkloadError(f"Dataset {dataset.name!r} has no input files{wanted}")
            if len(keys) > MAX_INPUT_FILES:
                raise WorkloadError(
                    f"Dataset {dataset.name!r} has {len(keys)} files; a job takes at most {MAX_INPUT_FILES}"
                )
            return keys

    keys = [key for key in storage.list(dataset.storage_prefix) if extensions is None or extension(key) in extensions]
    if not keys:
        wanted = f" ({', '.join(sorted(extensions))})" if extensions else ""
        raise WorkloadError(f"Dataset {dataset.name!r} has no input files{wanted}")
    if len(keys) > MAX_INPUT_FILES:
        raise WorkloadError(f"Dataset {dataset.name!r} has {len(keys)} files; a job takes at most {MAX_INPUT_FILES}")
    return keys


def pick(keys: list[str], seed: int, index: int, purpose: str) -> int:
    """Position in ``keys`` of the file used for item ``index``: drawn from (seed, index) only, on
    its own stream (so it neither depends on nor shifts other random draws)."""
    return random.Random(f"xgpu:{purpose}:{seed}:{index}").randrange(len(keys))


def local_path(directory: str, keys: list[str], position: int) -> str:
    """Where file ``position`` is downloaded: a name made of its position (never of the key, which
    is user data) and its extension."""
    suffix = extension(keys[position])
    return f"{directory}/{position:06d}" + (f".{suffix}" if suffix else "")


def dataset_inputs(storage, keys: list[str], positions, directory: str) -> list[dict[str, str]]:
    """``Assignment.inputs`` for the files at ``positions`` (each downloaded once)."""
    return [
        {"url": storage.presign_get(keys[position]), "path": local_path(directory, keys, position)}
        for position in sorted(set(positions))
    ]


# --- folders whose file names matter (e.g. an AI model: config.json, weights, tokenizer) --------

MAX_FOLDER_FILES = 1_000
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")


def folder_files(storage, prefix: str, what: str) -> list[str]:
    """Names of the files under ``prefix``, relative to it, sorted. They keep their names in the
    container, so each path segment must be plain (no "..", no odd characters). Hidden files and
    folders (e.g. the ``.cache/`` of a downloaded Hugging Face snapshot) are left out."""
    names = sorted(
        name
        for name in (key[len(prefix) :] for key in storage.list(prefix))
        if not any(segment.startswith(".") and segment not in (".", "..") for segment in name.split("/"))
    )
    if not names:
        raise WorkloadError(f"The {what} has no files")
    if len(names) > MAX_FOLDER_FILES:
        raise WorkloadError(f"The {what} has {len(names)} files; at most {MAX_FOLDER_FILES}")
    for name in names:
        if not all(_SAFE_SEGMENT.match(segment) for segment in name.split("/")):
            raise WorkloadError(f"The {what} has a file name that cannot be used: {name[:200]!r}")
    return names


def folder_inputs(storage, prefix: str, names: list[str], directory: str) -> list[dict[str, str]]:
    """``Assignment.inputs`` recreating the folder under ``directory``."""
    return [{"url": storage.presign_get(prefix + name), "path": f"{directory}/{name}"} for name in names]


# --- checkpoints of an earlier attempt (long runs that resume) ------------------------------------

CHECKPOINTS = "checkpoints"  # folder of the output a node syncs while it runs (Outputs.sync_dirs)
RESUME_DIR = f"{WORK_IN}/checkpoints"


def resume_inputs(storage, output_prefix: str) -> list[dict[str, str]]:
    """``Assignment.inputs`` of the checkpoints an earlier attempt uploaded under
    ``<output_prefix>checkpoints/``, into RESUME_DIR.

    When versioned generations (``gen-<NNNNNN>/``) exist (T03), strictly selects ONLY the latest
    complete, SHA-256-verified ``COMMITTED`` generation and ignores any partial/interrupted upload.
    Falls back to legacy unversioned checkpoint folders only when no ``gen-*`` prefix is present.
    """
    from xgpu.workloads.checkpoints import (
        MANIFEST_FILENAME,
        latest_committed_generation,
        list_generation_numbers,
    )

    gens = list_generation_numbers(storage, output_prefix)
    if gens:
        selected = latest_committed_generation(storage, output_prefix, verify_hashes=True)
        if selected is None:
            return []  # only partial/uncommitted generations exist: never resume from corrupt state
        _manifest, gen_prefix, shard_rel_paths = selected
        names = sorted([*shard_rel_paths, MANIFEST_FILENAME])
        return folder_inputs(storage, gen_prefix, names, RESUME_DIR)

    prefix = f"{output_prefix}{CHECKPOINTS}/"
    if not storage.list(prefix):
        return []
    try:
        return folder_inputs(storage, prefix, folder_files(storage, prefix, "checkpoint folder"), RESUME_DIR)
    except WorkloadError:
        return []
