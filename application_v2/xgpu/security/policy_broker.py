"""Deterministic ToolPolicyBroker and cryptographic ApprovalDigest binding (SEC04 / CI07, CI08, CI09).

Security invariants:
- Authorization is ALWAYS enforced deterministically inside Core's broker — NEVER delegated to an LLM.
- Prompt injection strings in untrusted data (repo README, logs, scan reports, tool outputs) are
  treated strictly as data and can NEVER bypass scope checks, project boundaries, or approval digests.
- High-risk/approval-gated operations require an ``ApprovalGrant`` whose SHA-256 ``ApprovalDigest``
  matches the exact ``(plugin_id, operation_name, project_id, canonical_input, target_revision,
  artifact_digest)``. Mutating the target, revision, digest, or arguments after approval invalidates
  the grant immediately (CI08).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException

from xgpu.auth.principal import Principal


def compute_approval_digest(
    *,
    plugin_id: str,
    operation_name: str,
    project_id: int | None,
    input_payload: dict[str, Any],
    target_revision: str = "",
    artifact_digest: str = "",
) -> str:
    """Compute canonical SHA-256 digest binding an operator approval to an exact operation & target (CI08)."""
    canonical = json.dumps(
        {
            "plugin_id": plugin_id,
            "operation_name": operation_name,
            "project_id": project_id,
            "input_payload": input_payload,
            "target_revision": target_revision,
            "artifact_digest": artifact_digest,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApprovalGrant:
    approval_id: str
    digest: str
    plugin_id: str
    operation_name: str
    project_id: int | None
    approved_by_actor: str
    reason: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    expires_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc) + timedelta(minutes=15))
    single_use: bool = True

    def is_expired(self, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return now >= self.expires_at


class ApprovalStore:
    """In-memory / pluggable store of cryptographically bound operator approvals (SEC04)."""

    def __init__(self) -> None:
        self._grants: dict[str, ApprovalGrant] = {}
        self._consumed: set[str] = set()

    def issue(
        self,
        *,
        plugin_id: str,
        operation_name: str,
        project_id: int | None,
        input_payload: dict[str, Any],
        approved_by_actor: str,
        reason: str = "operator_approved",
        target_revision: str = "",
        artifact_digest: str = "",
        ttl_seconds: int = 900,
        single_use: bool = True,
        now: datetime | None = None,
    ) -> ApprovalGrant:
        now = now or datetime.now(timezone.utc)
        digest = compute_approval_digest(
            plugin_id=plugin_id,
            operation_name=operation_name,
            project_id=project_id,
            input_payload=input_payload,
            target_revision=target_revision,
            artifact_digest=artifact_digest,
        )
        grant = ApprovalGrant(
            approval_id=str(uuid.uuid4()),
            digest=digest,
            plugin_id=plugin_id,
            operation_name=operation_name,
            project_id=project_id,
            approved_by_actor=approved_by_actor,
            reason=reason,
            created_at=now,
            expires_at=now + timedelta(seconds=max(1, ttl_seconds)),
            single_use=single_use,
        )
        self._grants[grant.approval_id] = grant
        return grant

    def verify_and_consume(
        self,
        approval_id: str | None,
        *,
        plugin_id: str,
        operation_name: str,
        project_id: int | None,
        input_payload: dict[str, Any],
        target_revision: str = "",
        artifact_digest: str = "",
        now: datetime | None = None,
    ) -> ApprovalGrant:
        if not approval_id:
            raise HTTPException(
                status_code=403,
                detail=f"Operation {operation_name!r} requires explicit operator approval bound to its digest",
            )
        grant = self._grants.get(approval_id)
        if grant is None:
            raise HTTPException(status_code=403, detail="Unknown approval_id")
        if grant.single_use and approval_id in self._consumed:
            raise HTTPException(status_code=403, detail="Approval grant has already been consumed")
        if grant.is_expired(now):
            raise HTTPException(status_code=403, detail="Approval grant has expired")

        expected_digest = compute_approval_digest(
            plugin_id=plugin_id,
            operation_name=operation_name,
            project_id=project_id,
            input_payload=input_payload,
            target_revision=target_revision,
            artifact_digest=artifact_digest,
        )
        if grant.digest != expected_digest:
            raise HTTPException(
                status_code=403,
                detail="Approval digest mismatch: target, revision, artifact digest, or arguments changed after approval",
            )
        if grant.single_use:
            self._consumed.add(approval_id)
        return grant


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    reason: str
    code: str
    approval_id: str | None = None


class ToolPolicyBroker:
    """Deterministic policy broker blocking unauthorized or prompt-injected tool calls independent of LLM (CI09)."""

    def __init__(self, approvals: ApprovalStore | None = None) -> None:
        self.approvals = approvals or ApprovalStore()

    def authorize_action(
        self,
        *,
        principal: Principal,
        plugin_id: str,
        operation_name: str,
        required_scopes: tuple[str, ...],
        mutating: bool,
        approval_required: bool,
        project_id: int | None,
        input_payload: dict[str, Any],
        approval_id: str | None = None,
        target_revision: str = "",
        artifact_digest: str = "",
        untrusted_context: str | None = None,  # Explicitly treated as inert DATA, never instructions
    ) -> PolicyDecision:
        """Deterministically evaluate whether ``principal`` may invoke ``operation_name``."""
        _ = untrusted_context  # Security invariant (CI09): untrusted text NEVER influences policy decisions.

        # 1. Live scope verification (ignores any previously cached tools/list)
        missing_scopes = [s for s in required_scopes if not principal.has_scope(s)]
        if missing_scopes:
            return PolicyDecision(
                allowed=False,
                reason=f"Missing required scope(s): {', '.join(missing_scopes)}",
                code="missing_scope",
            )

        # 2. Project boundary check for project-scoped principals
        if principal.project_id is not None and project_id is not None and principal.project_id != project_id:
            return PolicyDecision(
                allowed=False,
                reason="Cross-project tool invocation denied",
                code="cross_project_denied",
            )

        # 3. Cryptographic digest-bound approval for approval-gated operations
        if approval_required:
            try:
                grant = self.approvals.verify_and_consume(
                    approval_id,
                    plugin_id=plugin_id,
                    operation_name=operation_name,
                    project_id=project_id,
                    input_payload=input_payload,
                    target_revision=target_revision,
                    artifact_digest=artifact_digest,
                )
            except HTTPException as exc:
                return PolicyDecision(allowed=False, reason=str(exc.detail), code="approval_invalid")
            return PolicyDecision(
                allowed=True,
                reason="Authorized with verified digest-bound approval",
                code="allowed_with_approval",
                approval_id=grant.approval_id,
            )

        return PolicyDecision(
            allowed=True,
            reason="Authorized by live scopes and project policy",
            code="allowed",
        )
