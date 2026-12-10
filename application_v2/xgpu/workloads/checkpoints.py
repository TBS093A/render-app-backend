"""Atomic checkpoint generations (commit-manifest-last) and CheckpointPolicy (T02 + T03).

Protocol:
- Shards are uploaded into a unique generation prefix: ``<output_prefix>checkpoints/gen-<NNNNNN>/...``
- Only after every shard of every rank is written is ``gen-<NNNNNN>/manifest.json`` written with
  ``status = "COMMITTED"`` and SHA-256 digests of every shard.
- ``latest_committed_generation`` scans generations newest-first and verifies that ``manifest.json``
  exists, is ``COMMITTED``, covers all ranks ``0..world_size-1``, and every shard exists in storage
  with matching SHA-256. Any partial/interrupted generation is ignored so resume always selects the
  last complete generation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from xgpu.storage.base import Storage

CHECKPOINTS_DIR = "checkpoints"
MANIFEST_FILENAME = "manifest.json"
_GEN_RE = re.compile(r"^gen-(\d+)/")
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class CheckpointPolicy:
    """Framework-level checkpointing and retention policy (T02)."""

    save_every_steps: int = 50
    keep_last: int = 2
    keep_best_metric: str | None = None
    resume_from_latest: bool = True

    def __post_init__(self) -> None:
        if self.save_every_steps < 0:
            raise ValueError("save_every_steps must be >= 0")
        if self.keep_last < 1:
            raise ValueError("keep_last must be >= 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "save_every_steps": self.save_every_steps,
            "keep_last": self.keep_last,
            "keep_best_metric": self.keep_best_metric,
            "resume_from_latest": self.resume_from_latest,
        }


@dataclass(frozen=True)
class CheckpointShard:
    path: str  # relative path inside gen-<NNNNNN>/
    sha256: str
    size_bytes: int
    rank: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "rank": self.rank,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CheckpointShard:
        return cls(
            path=str(raw["path"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),
            rank=int(raw.get("rank", 0)),
        )


@dataclass(frozen=True)
class CheckpointManifest:
    """Commit-last manifest certifying a complete checkpoint generation across ranks (T03)."""

    generation: int
    step: int
    world_size: int = 1
    status: str = "COMMITTED"
    shards: tuple[CheckpointShard, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)
    committed_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "step": self.step,
            "world_size": self.world_size,
            "status": self.status,
            "shards": [s.to_dict() for s in self.shards],
            "metrics": dict(self.metrics),
            "committed_at": self.committed_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CheckpointManifest:
        if not isinstance(raw, dict):
            raise ValueError("manifest must be a JSON object")
        return cls(
            generation=int(raw["generation"]),
            step=int(raw["step"]),
            world_size=int(raw.get("world_size", 1)),
            status=str(raw.get("status", "")),
            shards=tuple(CheckpointShard.from_dict(s) for s in raw.get("shards") or ()),
            metrics=dict(raw.get("metrics") or {}),
            committed_at=str(raw.get("committed_at") or ""),
        )


def generation_prefix(output_prefix: str, generation: int) -> str:
    return f"{output_prefix}{CHECKPOINTS_DIR}/gen-{generation:06d}/"


def commit_generation_manifest(
    storage: Storage,
    output_prefix: str,
    manifest: CheckpointManifest,
) -> str:
    """Verify every declared shard exists with matching SHA-256, then write manifest.json last (T03)."""
    if manifest.status != "COMMITTED":
        raise ValueError("Only COMMITTED manifests may be published")
    gen_pref = generation_prefix(output_prefix, manifest.generation)
    ranks_present = {shard.rank for shard in manifest.shards}
    expected_ranks = set(range(max(1, manifest.world_size)))
    if not expected_ranks.issubset(ranks_present):
        missing_ranks = sorted(expected_ranks - ranks_present)
        raise ValueError(f"Cannot commit generation {manifest.generation}: missing ranks {missing_ranks}")
    for shard in manifest.shards:
        key = f"{gen_pref}{shard.path.lstrip('/')}"
        actual = storage.sha256(key)
        if actual != shard.sha256:
            raise ValueError(f"Shard checksum mismatch for {shard.path}: expected {shard.sha256}, got {actual}")
    manifest_key = f"{gen_pref}{MANIFEST_FILENAME}"
    storage.put_bytes(manifest_key, json.dumps(manifest.to_dict(), sort_keys=True).encode("utf-8"))
    return manifest_key


def _verify_generation(
    storage: Storage,
    gen_pref: str,
    all_keys: set[str],
    *,
    verify_hashes: bool = True,
) -> tuple[CheckpointManifest, list[str]] | None:
    manifest_key = f"{gen_pref}{MANIFEST_FILENAME}"
    if manifest_key not in all_keys:
        return None
    try:
        raw = json.loads(storage.read(manifest_key, _MAX_MANIFEST_BYTES).decode("utf-8"))
        manifest = CheckpointManifest.from_dict(raw)
    except Exception:
        return None
    if manifest.status != "COMMITTED" or not manifest.shards:
        return None
    expected_ranks = set(range(max(1, manifest.world_size)))
    if not expected_ranks.issubset({s.rank for s in manifest.shards}):
        return None

    shard_rel_paths: list[str] = []
    for shard in manifest.shards:
        rel = shard.path.lstrip("/")
        key = f"{gen_pref}{rel}"
        if key not in all_keys:
            return None
        if verify_hashes:
            try:
                if storage.sha256(key) != shard.sha256:
                    return None
            except Exception:
                return None
        shard_rel_paths.append(rel)
    return manifest, sorted(shard_rel_paths)


def list_generation_numbers(storage: Storage, output_prefix: str) -> list[int]:
    """Return all generation numbers found under ``<output_prefix>checkpoints/gen-*/``, sorted ascending."""
    base = f"{output_prefix}{CHECKPOINTS_DIR}/"
    gens: set[int] = set()
    for key in storage.list(base):
        rel = key[len(base) :]
        match = _GEN_RE.match(rel)
        if match:
            gens.add(int(match.group(1)))
    return sorted(gens)


def latest_committed_generation(
    storage: Storage,
    output_prefix: str,
    *,
    verify_hashes: bool = True,
) -> tuple[CheckpointManifest, str, list[str]] | None:
    """Select the newest COMPLETE and VERIFIED committed generation, skipping partial uploads (T03).

    Returns ``(manifest, generation_prefix, relative_shard_paths)`` or ``None``.
    """
    base = f"{output_prefix}{CHECKPOINTS_DIR}/"
    all_keys = set(storage.list(base))
    if not all_keys:
        return None
    gens: set[int] = set()
    for key in all_keys:
        match = _GEN_RE.match(key[len(base) :])
        if match:
            gens.add(int(match.group(1)))
    for gen in sorted(gens, reverse=True):
        gen_pref = generation_prefix(output_prefix, gen)
        verified = _verify_generation(storage, gen_pref, all_keys, verify_hashes=verify_hashes)
        if verified is not None:
            manifest, rel_paths = verified
            return manifest, gen_pref, rel_paths
    return None
