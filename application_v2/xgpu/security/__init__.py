"""Security primitives: artifact provenance and supply-chain verification (SEC05)."""

from xgpu.security.provenance import (
    ArtifactProvenance,
    ProvenanceErrorCode,
    ProvenanceVerificationError,
    ProvenanceViolation,
    TrustedReleasePolicy,
    sha256_file,
    verify_provenance,
)

__all__ = [
    "ArtifactProvenance",
    "ProvenanceErrorCode",
    "ProvenanceVerificationError",
    "ProvenanceViolation",
    "TrustedReleasePolicy",
    "sha256_file",
    "verify_provenance",
]
