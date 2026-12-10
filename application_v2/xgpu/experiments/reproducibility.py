"""Immutable RunManifest & Clone-and-Rerun Reproducibility Verification (Stage T1: M04).

Design invariants:
- Resolves OCI ``image_digest`` (``@sha256:...``), code SHA/digest, dependency lockfile digest,
  CUDA/driver/framework versions, dataset versions, model versions, params & seed at SUBMIT time.
- ``clone_and_rerun`` pins the EXACT original versions & digests; if any referenced artifact/version
  was deleted, it fails explicitly with ``ArtifactUnavailableError`` instead of silently substituting
  a mutable ``:latest`` tag.
- Explicitly notes GPU nondeterminism caveat (reproducibility pins inputs/environment, not bit-exact
  floating-point determinism across hardware).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ArtifactUnavailableError(LookupError):
    """Raised when clone-and-rerun detects a deleted or missing pinned artifact/dataset/model version."""


@dataclass(frozen=True)
class RunManifest:
    git_sha: str
    image_digest: str  # MUST be @sha256:... resolved at submit time
    lockfile_digest: str
    framework: str
    cuda_version: str
    driver_version: str
    dataset_version_ids: tuple[str, ...] = ()
    model_version_ids: tuple[str, ...] = ()
    params: dict[str, Any] = field(default_factory=dict)
    seed: int | None = None
    code_patch_digest: str | None = None
    bit_exact_gpu_guarantee: bool = False  # Honest contract per M04

    def __post_init__(self) -> None:
        if "@sha256:" not in self.image_digest and not self.image_digest.startswith("sha256:"):
            raise ValueError("RunManifest.image_digest must be a digest-pinned OCI reference (never mutable :latest)")

    def to_dict(self) -> dict[str, Any]:
        return {
            "git_sha": self.git_sha,
            "code_patch_digest": self.code_patch_digest,
            "image_digest": self.image_digest,
            "lockfile_digest": self.lockfile_digest,
            "framework": self.framework,
            "cuda_version": self.cuda_version,
            "driver_version": self.driver_version,
            "dataset_version_ids": list(self.dataset_version_ids),
            "model_version_ids": list(self.model_version_ids),
            "params": dict(self.params),
            "seed": self.seed,
            "bit_exact_gpu_guarantee": self.bit_exact_gpu_guarantee,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunManifest:
        return cls(
            git_sha=str(data["git_sha"]),
            code_patch_digest=data.get("code_patch_digest"),
            image_digest=str(data["image_digest"]),
            lockfile_digest=str(data["lockfile_digest"]),
            framework=str(data["framework"]),
            cuda_version=str(data["cuda_version"]),
            driver_version=str(data["driver_version"]),
            dataset_version_ids=tuple(data.get("dataset_version_ids") or ()),
            model_version_ids=tuple(data.get("model_version_ids") or ()),
            params=dict(data.get("params") or {}),
            seed=data.get("seed"),
            bit_exact_gpu_guarantee=bool(data.get("bit_exact_gpu_guarantee", False)),
        )


def build_clone_spec(
    manifest: RunManifest,
    *,
    available_model_versions: set[str],
    available_dataset_versions: set[str],
) -> dict[str, Any]:
    """Verify every pinned model/dataset version still exists before cloning a run (M04)."""
    missing_models = [m for m in manifest.model_version_ids if m not in available_model_versions]
    missing_datasets = [d for d in manifest.dataset_version_ids if d not in available_dataset_versions]
    if missing_models or missing_datasets:
        raise ArtifactUnavailableError(
            f"Cannot clone run: missing pinned artifact(s) models={missing_models}, datasets={missing_datasets} "
            "(refusing silent fallback to :latest)"
        )
    return {
        "image_digest": manifest.image_digest,
        "git_sha": manifest.git_sha,
        "lockfile_digest": manifest.lockfile_digest,
        "dataset_version_ids": list(manifest.dataset_version_ids),
        "model_version_ids": list(manifest.model_version_ids),
        "params": dict(manifest.params),
        "seed": manifest.seed,
        "bit_exact_gpu_guarantee": manifest.bit_exact_gpu_guarantee,
    }
