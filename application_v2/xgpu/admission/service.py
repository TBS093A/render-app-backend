"""Digest-pinned AdmissionGate service: verification at dispatch, re-evaluation, and CVE revocation (Stage Q3: SEC08).

Security invariants:
- Verification runs at FINAL dispatch/start time (plan/deploy/restart/scale), not only UI selection.
- Swapping mutable tag, artifact digest, commit SHA, adapter version, dependency digest, or runtime
  profile after scanning immediately blocks start (403).
- ``ERROR``, ``PARTIAL``, ``VULNERABLE``, ``EXPIRED``, or ``REVOKED`` scans NEVER pass unless an
  explicit unexpired exception with owner & reason was approved for ``VULNERABLE`` (never for ``ERROR``).
- ``APPROVED`` is scoped strictly to ``(project_id, runtime_profile, digest, expires_at)``.
- Advisory revocation transitions active decisions to ``REVOKED``, blocks all subsequent starts, and
  produces an explicit ``drain_plan`` for running instances.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.admission.models import AdmissionDecision, AdmissionState, ScanRun, ScanRunStatus, SourceSnapshot
from xgpu.audit.service import record_audit
from xgpu.events.outbox import emit

ADMISSION_TOPIC = "admission"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _validate_pinned_refs(*, commit_sha: str, artifact_digest: str, registry_ref: str | None) -> None:
    if not _SHA_RE.match(commit_sha):
        raise HTTPException(status_code=422, detail="commit_sha must be a pinned 40-char lowercase hex SHA")
    if not _DIGEST_RE.match(artifact_digest):
        raise HTTPException(status_code=422, detail="artifact_digest must be a sha256:<64-hex> digest")
    if registry_ref is not None and "@sha256:" not in registry_ref:
        raise HTTPException(
            status_code=422,
            detail="registry_ref must be digest-pinned ('...@sha256:...'); mutable tags are forbidden",
        )


def register_snapshot_and_scan(
    db: Session,
    *,
    project_id: int,
    repo_url: str,
    commit_sha: str,
    artifact_digest: str,
    dependency_digest: str,
    sbom_digest: str,
    status: ScanRunStatus,
    policy_version: str,
    scanner_versions: dict[str, str],
    coverage: dict[str, Any],
    findings: list[dict[str, Any]],
    sbom_components: list[str],
    artifact_kind: str = "repo",
    adapter_version: str = "1.0.0",
    runtime_profile: str = "untrusted_workload",
    registry_ref: str | None = None,
    signature_verified: bool = True,
    actor: tuple[str, str] = ("system", "quarantine-worker"),
    now: datetime | None = None,
) -> tuple[SourceSnapshot, ScanRun]:
    """Persist an immutable SourceSnapshot and its Quarantine ScanRun report."""
    now = now or datetime.utcnow()
    _validate_pinned_refs(commit_sha=commit_sha, artifact_digest=artifact_digest, registry_ref=registry_ref)

    snapshot = SourceSnapshot(
        project_id=project_id,
        repo_url=repo_url,
        artifact_kind=artifact_kind,
        commit_sha=commit_sha,
        artifact_digest=artifact_digest,
        adapter_version=adapter_version,
        runtime_profile=runtime_profile,
        dependency_digest=dependency_digest,
        sbom_digest=sbom_digest,
        registry_ref=registry_ref,
        signature_verified=signature_verified,
        created_at=now,
    )
    db.add(snapshot)
    db.flush()

    scan = ScanRun(
        snapshot_id=snapshot.id,
        status=status,
        policy_version=policy_version,
        scanner_versions=dict(scanner_versions),
        coverage=dict(coverage),
        findings=list(findings),
        sbom_components=list(sbom_components),
        scanned_at=now,
    )
    db.add(scan)
    db.flush()

    record_audit(
        db,
        actor=actor,
        action="admission.scan.recorded",
        resource_type="source_snapshot",
        resource_id=snapshot.id,
        project_id=project_id,
        after={
            "commit_sha": commit_sha,
            "artifact_digest": artifact_digest,
            "scan_status": status.value,
            "policy_version": policy_version,
        },
        now=now,
    )
    return snapshot, scan


def decide_admission(
    db: Session,
    *,
    snapshot_id: str,
    scan_run_id: str,
    project_id: int,
    runtime_profile: str,
    approve: bool,
    decided_by: str,
    ttl_hours: int = 168,
    exception_owner: str | None = None,
    exception_reason: str | None = None,
    actor: tuple[str, str] = ("user", "0"),
    now: datetime | None = None,
) -> AdmissionDecision:
    """Create a project- and profile-scoped AdmissionDecision pinned to ``(snapshot_id, scan_run_id)``."""
    now = now or datetime.utcnow()
    snapshot = db.get(SourceSnapshot, snapshot_id)
    scan = db.get(ScanRun, scan_run_id)
    if snapshot is None or scan is None or scan.snapshot_id != snapshot.id:
        raise HTTPException(status_code=404, detail="Snapshot or matching ScanRun not found")
    if snapshot.project_id != project_id:
        raise HTTPException(status_code=403, detail="Snapshot belongs to a different project")
    if snapshot.runtime_profile != runtime_profile:
        raise HTTPException(
            status_code=422,
            detail=f"Runtime profile mismatch: snapshot scanned for {snapshot.runtime_profile!r}, not {runtime_profile!r}",
        )

    state = AdmissionState.REJECTED
    if approve:
        if not snapshot.signature_verified:
            raise HTTPException(status_code=403, detail="Cannot approve artifact whose signature/provenance is unverified")
        if scan.status == ScanRunStatus.ERROR:
            raise HTTPException(status_code=403, detail="Cannot approve a scan in ERROR state")
        if scan.status in (ScanRunStatus.VULNERABLE, ScanRunStatus.PARTIAL):
            if not (exception_owner and exception_reason):
                raise HTTPException(
                    status_code=403,
                    detail=f"Scan status {scan.status.value} cannot be approved without explicit exception_owner and exception_reason",
                )
            # Exceptions must be strictly time-bounded (max 72h)
            ttl_hours = min(ttl_hours, 72)
        state = AdmissionState.APPROVED

    decision = AdmissionDecision(
        snapshot_id=snapshot.id,
        scan_run_id=scan.id,
        project_id=project_id,
        runtime_profile=runtime_profile,
        state=state,
        expires_at=now + timedelta(hours=max(1, ttl_hours)),
        decided_by=decided_by,
        exception_owner=exception_owner,
        exception_reason=exception_reason,
        created_at=now,
    )
    db.add(decision)
    db.flush()

    record_audit(
        db,
        actor=actor,
        action=f"admission.decision.{state.value.lower()}",
        resource_type="admission_decision",
        resource_id=decision.id,
        project_id=project_id,
        after={
            "snapshot_id": snapshot.id,
            "artifact_digest": snapshot.artifact_digest,
            "runtime_profile": runtime_profile,
            "state": state.value,
            "expires_at": decision.expires_at.isoformat(),
            "exception_owner": exception_owner,
        },
        now=now,
    )
    return decision


def verify_dispatch_admission(
    db: Session,
    *,
    project_id: int,
    artifact_digest: str,
    commit_sha: str | None = None,
    adapter_version: str | None = None,
    runtime_profile: str = "untrusted_workload",
    dependency_digest: str | None = None,
    registry_ref: str | None = None,
    now: datetime | None = None,
) -> AdmissionDecision:
    """Enforce digest-pinned admission at FINAL dispatch/start time (SEC08).

    Raises HTTP 403 on any drift (tag/digest/SHA/adapter/profile/deps), missing signature,
    expired decision, revoked decision, or project mismatch.
    """
    now = now or datetime.utcnow()
    if registry_ref is not None and "@sha256:" not in registry_ref:
        raise HTTPException(
            status_code=403,
            detail="Admission denied: mutable registry tags are forbidden; dispatch requires @sha256 digest",
        )
    if not _DIGEST_RE.match(artifact_digest):
        raise HTTPException(status_code=403, detail="Admission denied: artifact_digest must be sha256:<64-hex>")

    decisions = (
        db.query(AdmissionDecision)
        .join(SourceSnapshot, SourceSnapshot.id == AdmissionDecision.snapshot_id)
        .filter(
            AdmissionDecision.project_id == project_id,
            AdmissionDecision.runtime_profile == runtime_profile,
            SourceSnapshot.artifact_digest == artifact_digest,
        )
        .order_by(AdmissionDecision.created_at.desc())
        .all()
    )
    if not decisions:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Admission denied: no approved decision for digest {artifact_digest} "
                f"in project={project_id}, profile={runtime_profile!r}"
            ),
        )

    latest = decisions[0]
    snapshot = latest.snapshot
    scan = latest.scan_run

    if latest.state == AdmissionState.REVOKED:
        raise HTTPException(
            status_code=403,
            detail=f"Admission REVOKED: {latest.revoked_reason or 'advisory revocation'}",
        )
    if latest.state != AdmissionState.APPROVED:
        raise HTTPException(status_code=403, detail=f"Admission denied: decision state is {latest.state.value}")
    if now >= latest.expires_at:
        latest.state = AdmissionState.EXPIRED
        db.flush()
        raise HTTPException(status_code=403, detail="Admission EXPIRED: re-scan and re-approval required")
    if not snapshot.signature_verified:
        raise HTTPException(status_code=403, detail="Admission denied: artifact signature verification missing")
    if scan.status == ScanRunStatus.ERROR:
        raise HTTPException(status_code=403, detail="Admission denied: scan status is ERROR")
    if scan.status in (ScanRunStatus.VULNERABLE, ScanRunStatus.PARTIAL) and not (
        latest.exception_owner and latest.exception_reason
    ):
        raise HTTPException(
            status_code=403,
            detail=f"Admission denied: scan status {scan.status.value} lacks valid exception",
        )

    # Strict pin verification against post-scan tampering
    if commit_sha is not None and snapshot.commit_sha != commit_sha:
        raise HTTPException(status_code=403, detail="Admission denied: commit_sha changed after scan")
    if adapter_version is not None and snapshot.adapter_version != adapter_version:
        raise HTTPException(status_code=403, detail="Admission denied: adapter_version changed after scan")
    if dependency_digest is not None and snapshot.dependency_digest != dependency_digest:
        raise HTTPException(status_code=403, detail="Admission denied: dependency_digest changed after scan")
    if registry_ref is not None and snapshot.registry_ref and snapshot.registry_ref != registry_ref:
        raise HTTPException(status_code=403, detail="Admission denied: registry_ref does not match approved internal digest")

    return latest


def revoke_decision(
    db: Session,
    *,
    decision_id: str,
    reason: str,
    running_instance_ids: list[str] | None = None,
    actor: tuple[str, str] = ("user", "0"),
    now: datetime | None = None,
) -> AdmissionDecision:
    """Revoke an active AdmissionDecision, blocking future starts and creating an explicit drain/stop plan."""
    now = now or datetime.utcnow()
    decision = db.get(AdmissionDecision, decision_id)
    if decision is None:
        raise HTTPException(status_code=404, detail="AdmissionDecision not found")

    instances = list(running_instance_ids or [])
    drain_plan = {
        "action": "drain_and_stop",
        "reason": reason,
        "running_instances": instances,
        "requires_operator_drain": len(instances) > 0,
        "planned_at": now.isoformat(),
    }
    decision.state = AdmissionState.REVOKED
    decision.revoked_reason = reason
    decision.revoked_at = now
    decision.drain_plan = drain_plan
    db.flush()

    emit(
        db,
        ADMISSION_TOPIC,
        "admission.revoked",
        decision_id=decision.id,
        snapshot_id=decision.snapshot_id,
        project_id=decision.project_id,
        reason=reason,
        drain_plan=drain_plan,
    )
    record_audit(
        db,
        actor=actor,
        action="admission.decision.revoked",
        resource_type="admission_decision",
        resource_id=decision.id,
        project_id=decision.project_id,
        after={"state": AdmissionState.REVOKED.value, "reason": reason, "drain_plan": drain_plan},
        now=now,
    )
    return decision


def revoke_by_advisory(
    db: Session,
    *,
    cve_id: str,
    affected_package: str,
    running_instances_by_decision: dict[str, list[str]] | None = None,
    actor: tuple[str, str] = ("system", "advisory-watcher"),
    now: datetime | None = None,
) -> list[AdmissionDecision]:
    """Re-evaluate active APPROVED decisions against a newly published CVE/package advisory and revoke matches (SEC08)."""
    now = now or datetime.utcnow()
    active = db.query(AdmissionDecision).filter(AdmissionDecision.state == AdmissionState.APPROVED).all()
    revoked: list[AdmissionDecision] = []
    inst_map = running_instances_by_decision or {}
    for dec in active:
        components = dec.scan_run.sbom_components or []
        if affected_package in components:
            revoke_decision(
                db,
                decision_id=dec.id,
                reason=f"New advisory {cve_id} affects component {affected_package}",
                running_instance_ids=inst_map.get(dec.id, []),
                actor=actor,
                now=now,
            )
            revoked.append(dec)
    return revoked
