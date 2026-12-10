"""REST API for Digest-Pinned Artifact Admission Control, Re-Scan, and Revocation (Stage Q3: SEC08)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.admission.models import AdmissionDecision, ScanRunStatus
from xgpu.admission.service import (
    decide_admission,
    register_snapshot_and_scan,
    revoke_by_advisory,
    revoke_decision,
    verify_dispatch_admission,
)
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.db import get_db
from xgpu.tenancy.service import require_project_access

router = APIRouter(prefix="/admission/v1", tags=["admission"])


class SnapshotScanIn(BaseModel):
    project_id: int
    repo_url: str = Field(min_length=4, max_length=512)
    artifact_kind: str = Field(default="repo", max_length=32)
    commit_sha: str = Field(min_length=40, max_length=64)
    artifact_digest: str = Field(min_length=10, max_length=128)
    adapter_version: str = Field(default="1.0.0", max_length=64)
    runtime_profile: str = Field(default="untrusted_workload", max_length=64)
    dependency_digest: str = Field(min_length=10, max_length=128)
    sbom_digest: str = Field(min_length=10, max_length=128)
    registry_ref: str | None = Field(default=None, max_length=512)
    signature_verified: bool = True
    status: ScanRunStatus
    policy_version: str = Field(min_length=1, max_length=64)
    scanner_versions: dict[str, str] = Field(default_factory=dict)
    coverage: dict[str, Any] = Field(default_factory=dict)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    sbom_components: list[str] = Field(default_factory=list)


class DecisionIn(BaseModel):
    snapshot_id: str
    scan_run_id: str
    project_id: int
    runtime_profile: str = Field(default="untrusted_workload", max_length=64)
    approve: bool = True
    ttl_hours: int = Field(default=168, ge=1, le=720)
    exception_owner: str | None = Field(default=None, max_length=128)
    exception_reason: str | None = Field(default=None, max_length=500)


class VerifyDispatchIn(BaseModel):
    project_id: int
    artifact_digest: str
    commit_sha: str | None = None
    adapter_version: str | None = None
    runtime_profile: str = "untrusted_workload"
    dependency_digest: str | None = None
    registry_ref: str | None = None


class RevokeDecisionIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    running_instance_ids: list[str] = Field(default_factory=list)


class AdvisoryRevokeIn(BaseModel):
    cve_id: str = Field(min_length=3, max_length=64)
    affected_package: str = Field(min_length=1, max_length=256)
    running_instances_by_decision: dict[str, list[str]] = Field(default_factory=dict)


def _serialize_decision(dec: AdmissionDecision) -> dict[str, Any]:
    return {
        "id": dec.id,
        "snapshot_id": dec.snapshot_id,
        "scan_run_id": dec.scan_run_id,
        "project_id": dec.project_id,
        "runtime_profile": dec.runtime_profile,
        "state": dec.state.value,
        "expires_at": dec.expires_at.isoformat(),
        "decided_by": dec.decided_by,
        "exception_owner": dec.exception_owner,
        "exception_reason": dec.exception_reason,
        "revoked_reason": dec.revoked_reason,
        "revoked_at": dec.revoked_at.isoformat() if dec.revoked_at else None,
        "drain_plan": dec.drain_plan,
        "artifact_digest": dec.snapshot.artifact_digest if dec.snapshot else None,
        "registry_ref": dec.snapshot.registry_ref if dec.snapshot else None,
    }


@router.post("/snapshots", status_code=201)
def api_record_snapshot_scan(
    data: SnapshotScanIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    require_project_access(db, principal, data.project_id, write=True)
    snap, scan = register_snapshot_and_scan(
        db,
        project_id=data.project_id,
        repo_url=data.repo_url,
        artifact_kind=data.artifact_kind,
        commit_sha=data.commit_sha,
        artifact_digest=data.artifact_digest,
        adapter_version=data.adapter_version,
        runtime_profile=data.runtime_profile,
        dependency_digest=data.dependency_digest,
        sbom_digest=data.sbom_digest,
        registry_ref=data.registry_ref,
        signature_verified=data.signature_verified,
        status=data.status,
        policy_version=data.policy_version,
        scanner_versions=data.scanner_versions,
        coverage=data.coverage,
        findings=data.findings,
        sbom_components=data.sbom_components,
        actor=(principal.kind.value, str(principal.actor_id)),
    )
    db.commit()
    return {
        "snapshot_id": snap.id,
        "scan_run_id": scan.id,
        "status": scan.status.value,
        "artifact_digest": snap.artifact_digest,
        "registry_ref": snap.registry_ref,
    }


@router.post("/decisions", status_code=201)
def api_create_decision(
    data: DecisionIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    require_project_access(db, principal, data.project_id, write=True)
    dec = decide_admission(
        db,
        snapshot_id=data.snapshot_id,
        scan_run_id=data.scan_run_id,
        project_id=data.project_id,
        runtime_profile=data.runtime_profile,
        approve=data.approve,
        decided_by=f"{principal.kind.value}:{principal.actor_id}",
        ttl_hours=data.ttl_hours,
        exception_owner=data.exception_owner,
        exception_reason=data.exception_reason,
        actor=(principal.kind.value, str(principal.actor_id)),
    )
    db.commit()
    return _serialize_decision(dec)


@router.post("/verify")
def api_verify_dispatch(
    data: VerifyDispatchIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    require_project_access(db, principal, data.project_id, write=False)
    dec = verify_dispatch_admission(
        db,
        project_id=data.project_id,
        artifact_digest=data.artifact_digest,
        commit_sha=data.commit_sha,
        adapter_version=data.adapter_version,
        runtime_profile=data.runtime_profile,
        dependency_digest=data.dependency_digest,
        registry_ref=data.registry_ref,
    )
    db.commit()
    return {"admitted": True, "decision": _serialize_decision(dec)}


@router.post("/decisions/{decision_id}/revoke")
def api_revoke_decision(
    decision_id: str,
    data: RevokeDecisionIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    existing = db.get(AdmissionDecision, decision_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="AdmissionDecision not found")
    require_project_access(db, principal, existing.project_id, write=True)
    dec = revoke_decision(
        db,
        decision_id=decision_id,
        reason=data.reason,
        running_instance_ids=data.running_instance_ids,
        actor=(principal.kind.value, str(principal.actor_id)),
    )
    db.commit()
    return _serialize_decision(dec)


@router.post("/advisories/revoke")
def api_revoke_by_advisory(
    data: AdvisoryRevokeIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin privileges required for fleet-wide advisory revocation")
    revoked = revoke_by_advisory(
        db,
        cve_id=data.cve_id,
        affected_package=data.affected_package,
        running_instances_by_decision=data.running_instances_by_decision,
        actor=(principal.kind.value, str(principal.actor_id)),
    )
    db.commit()
    return {"revoked_count": len(revoked), "decisions": [_serialize_decision(d) for d in revoked]}
