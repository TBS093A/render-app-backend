"""Verifiable artifact provenance, digest pinning and release trust policy (SEC05).

Provides deterministic verification of plugin/tool release artifacts before installation or
promotion: checks SHA-256 digest equality, full 40-char source commit SHA, allowed OIDC/signing
issuer, allowed release workflow identity, and SBOM linkage.

Note (A17 / SEC05): Provenance proves artifact origin and build integrity; it does not by itself
certify absence of malicious upstream code and complements SAST/SCA and runtime isolation.
"""

from __future__ import annotations

import enum
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class ProvenanceErrorCode(str, enum.Enum):
    INVALID_PROVENANCE = "INVALID_PROVENANCE"
    DIGEST_MISMATCH = "DIGEST_MISMATCH"
    COMMIT_SHA_MISMATCH = "COMMIT_SHA_MISMATCH"
    UNTRUSTED_ISSUER = "UNTRUSTED_ISSUER"
    UNTRUSTED_WORKFLOW = "UNTRUSTED_WORKFLOW"
    UNTRUSTED_REPOSITORY = "UNTRUSTED_REPOSITORY"
    MISSING_SBOM = "MISSING_SBOM"


@dataclass(frozen=True)
class ProvenanceViolation:
    code: ProvenanceErrorCode
    message: str


class ProvenanceVerificationError(ValueError):
    """Raised when an artifact fails provenance or digest verification."""

    def __init__(self, violations: list[ProvenanceViolation]) -> None:
        self.violations = tuple(violations)
        super().__init__("; ".join(f"[{v.code.value}] {v.message}" for v in violations))

    @property
    def codes(self) -> frozenset[ProvenanceErrorCode]:
        return frozenset(v.code for v in self.violations)


@dataclass(frozen=True)
class ArtifactProvenance:
    """Signed/attested origin record for a released container image, binary, or plugin bundle."""

    schema_version: str
    artifact_name: str
    version: str
    repository: str
    commit_sha: str
    digest: str  # "sha256:<64 hex>"
    builder_workflow: str  # e.g. "TBS093A/render-app-backend/.github/workflows/release.yml@refs/heads/develop"
    issuer: str  # e.g. "https://token.actions.githubusercontent.com"
    sbom_digest: str  # "sha256:<64 hex>"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtifactProvenance:
        required = (
            "schema_version",
            "artifact_name",
            "version",
            "repository",
            "commit_sha",
            "digest",
            "builder_workflow",
            "issuer",
            "sbom_digest",
        )
        missing = [field for field in required if not isinstance(data.get(field), str) or not data[field].strip()]
        if missing:
            raise ProvenanceVerificationError(
                [
                    ProvenanceViolation(
                        code=ProvenanceErrorCode.INVALID_PROVENANCE,
                        message=f"Provenance record missing required string fields: {', '.join(missing)}",
                    )
                ]
            )
        return cls(**{field: data[field].strip() for field in required})

    @classmethod
    def load(cls, path: Path | str) -> ArtifactProvenance:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def to_dict(self) -> dict[str, str]:
        return {
            "schema_version": self.schema_version,
            "artifact_name": self.artifact_name,
            "version": self.version,
            "repository": self.repository,
            "commit_sha": self.commit_sha,
            "digest": self.digest,
            "builder_workflow": self.builder_workflow,
            "issuer": self.issuer,
            "sbom_digest": self.sbom_digest,
        }


@dataclass(frozen=True)
class TrustedReleasePolicy:
    """Allowlist of issuers, repositories, and release workflows trusted to produce artifacts."""

    allowed_issuers: frozenset[str]
    allowed_workflows: frozenset[str]
    allowed_repositories: frozenset[str] = frozenset()


def sha256_file(path: Path | str) -> str:
    """Compute canonical ``sha256:<hex>`` digest of a local file."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def verify_provenance(
    provenance: ArtifactProvenance,
    *,
    actual_digest: str,
    policy: TrustedReleasePolicy,
    expected_commit_sha: str | None = None,
) -> None:
    """Verify artifact digest, source SHA, issuer, release workflow, and SBOM integrity.

    Raises :class:`ProvenanceVerificationError` listing every failed check.
    """
    violations: list[ProvenanceViolation] = []

    if provenance.schema_version != "1":
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.INVALID_PROVENANCE,
                message=f"Unsupported provenance schema_version {provenance.schema_version!r}",
            )
        )

    if not _SHA256_RE.match(provenance.digest) or not _SHA256_RE.match(actual_digest):
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.DIGEST_MISMATCH,
                message="Artifact digest must be canonical sha256:<64 lowercase hex>",
            )
        )
    elif provenance.digest != actual_digest:
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.DIGEST_MISMATCH,
                message=f"Artifact digest mismatch: provenance={provenance.digest}, actual={actual_digest}",
            )
        )

    if not _COMMIT_SHA_RE.match(provenance.commit_sha):
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.COMMIT_SHA_MISMATCH,
                message=f"Provenance commit_sha must be a full 40-char SHA, got {provenance.commit_sha!r}",
            )
        )
    elif expected_commit_sha is not None and provenance.commit_sha != expected_commit_sha:
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.COMMIT_SHA_MISMATCH,
                message=f"Commit SHA mismatch: provenance={provenance.commit_sha}, expected={expected_commit_sha}",
            )
        )

    if provenance.issuer not in policy.allowed_issuers:
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.UNTRUSTED_ISSUER,
                message=f"Issuer {provenance.issuer!r} is not in trusted policy allowlist",
            )
        )

    if provenance.builder_workflow not in policy.allowed_workflows:
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.UNTRUSTED_WORKFLOW,
                message=f"Workflow {provenance.builder_workflow!r} is not an allowed release workflow",
            )
        )

    if policy.allowed_repositories and provenance.repository not in policy.allowed_repositories:
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.UNTRUSTED_REPOSITORY,
                message=f"Repository {provenance.repository!r} is not in allowed_repositories",
            )
        )

    if not _SHA256_RE.match(provenance.sbom_digest):
        violations.append(
            ProvenanceViolation(
                code=ProvenanceErrorCode.MISSING_SBOM,
                message=f"Valid sha256 SBOM digest is required, got {provenance.sbom_digest!r}",
            )
        )

    if violations:
        raise ProvenanceVerificationError(violations)
