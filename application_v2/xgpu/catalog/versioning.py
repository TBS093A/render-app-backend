"""Immutable DatasetVersion & ArtifactManifest publishing, diffing and integrity verification (D01).

Staging uploads land under the open staging prefix; publishing copies every staged object into a
unique, immutable versioned prefix ``{user_id}/datasets/{dataset_id}/v/{version}/`` and records
per-file SHA-256 digests and object version IDs. An upload policy issued before seal targets only
the staging prefix and can never mutate a published version.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from xgpu.storage.base import Storage


@dataclass(frozen=True)
class ArtifactEntry:
    path: str  # relative path inside the version namespace
    key: str  # full object key in storage
    sha256: str
    size_bytes: int
    object_version_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "key": self.key,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "object_version_id": self.object_version_id,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ArtifactEntry:
        return cls(
            path=str(raw["path"]),
            key=str(raw["key"]),
            sha256=str(raw["sha256"]),
            size_bytes=int(raw["size_bytes"]),
            object_version_id=raw.get("object_version_id"),
        )


@dataclass(frozen=True)
class ArtifactManifest:
    dataset_id: int
    version: int
    prefix: str
    entries: tuple[ArtifactEntry, ...]
    manifest_sha256: str

    @property
    def file_count(self) -> int:
        return len(self.entries)

    @property
    def size_bytes(self) -> int:
        return sum(e.size_bytes for e in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "version": self.version,
            "prefix": self.prefix,
            "manifest_sha256": self.manifest_sha256,
            "entries": [e.to_dict() for e in self.entries],
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ArtifactManifest:
        return cls(
            dataset_id=int(raw["dataset_id"]),
            version=int(raw["version"]),
            prefix=str(raw["prefix"]),
            manifest_sha256=str(raw["manifest_sha256"]),
            entries=tuple(ArtifactEntry.from_dict(item) for item in raw.get("entries") or []),
        )

    def diff(self, parent: ArtifactManifest | None) -> dict[str, list[str]]:
        """Compare this manifest against ``parent`` by relative path and SHA-256 content hash."""
        prev = {e.path: e.sha256 for e in (parent.entries if parent else ())}
        curr = {e.path: e.sha256 for e in self.entries}
        added = sorted(p for p in curr if p not in prev)
        removed = sorted(p for p in prev if p not in curr)
        modified = sorted(p for p in curr if p in prev and curr[p] != prev[p])
        return {"added": added, "modified": modified, "removed": removed}

    def verify(self, storage: Storage) -> list[str]:
        """Verify every entry still exists in storage with an unmodified SHA-256 hash."""
        mismatches: list[str] = []
        for entry in self.entries:
            try:
                actual = storage.sha256(entry.key)
            except FileNotFoundError:
                mismatches.append(f"missing:{entry.path}")
                continue
            if actual != entry.sha256:
                mismatches.append(f"hash_mismatch:{entry.path}")
        return mismatches


def compute_manifest_digest(entries: tuple[ArtifactEntry, ...]) -> str:
    canonical = json.dumps(
        [{"path": e.path, "sha256": e.sha256, "size_bytes": e.size_bytes} for e in entries],
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def published_root_prefix(user_id: int, dataset_id: int) -> str:
    """Root prefix of all immutable published versions (disjoint from staging_prefix)."""
    return f"{user_id}/published/datasets/{dataset_id}/"


def version_prefix(user_id: int, dataset_id: int, version: int) -> str:
    return f"{published_root_prefix(user_id, dataset_id)}v/{version}/"


def publish_staged_version(
    storage: Storage,
    *,
    dataset_id: int,
    user_id: int,
    version: int,
    staging_prefix: str,
) -> ArtifactManifest:
    """Copy staged files into an immutable version namespace and compute SHA-256 ArtifactManifest."""
    sizes = storage.sizes(staging_prefix)
    staged_keys = sorted(sizes)
    target_prefix = version_prefix(user_id, dataset_id, version)
    entries: list[ArtifactEntry] = []
    for src_key in staged_keys:
        rel = src_key[len(staging_prefix) :].lstrip("/")
        if not rel:
            continue
        dst_key = f"{target_prefix}{rel}"
        obj_ver = storage.copy(src_key, dst_key)
        digest = storage.sha256(dst_key)
        entries.append(
            ArtifactEntry(
                path=rel,
                key=dst_key,
                sha256=digest,
                size_bytes=sizes[src_key],
                object_version_id=obj_ver,
            )
        )
    entries_tuple = tuple(sorted(entries, key=lambda e: e.path))
    return ArtifactManifest(
        dataset_id=dataset_id,
        version=version,
        prefix=target_prefix,
        entries=entries_tuple,
        manifest_sha256=compute_manifest_digest(entries_tuple),
    )
