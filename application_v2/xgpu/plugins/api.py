"""REST API for Plugin Registry, Capability Invocations, and Unified Operations (PLG02, PLG03, PLG04)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.config import get_settings
from xgpu.db import get_db
from xgpu.plugins.contract import PluginManifest
from xgpu.plugins.delegation import DelegationError, verify_delegation_token
from xgpu.plugins.models import OperationStatus, PluginHealthStatus, PluginInstallation, PluginOperation, PluginState
from xgpu.plugins.operations import (
    cancel_operation,
    invoke_plugin_capability,
    submit_operation,
    update_operation_callback,
)
from xgpu.plugins.registry import (
    check_dependencies_for_enable,
    check_plugin_health,
    disable_plugin,
    enable_plugin,
    find_enabled_dependents,
    get_installation_or_404,
    plugin_catalog_version,
    register_plugin,
)
from xgpu.plugins.sources import GitHubPluginSource, PluginRelease, PluginSource, PluginSourceError
from xgpu.plugins.transport import HttpPluginTransport, PluginTransport
from xgpu.security.policy_broker import ToolPolicyBroker
from xgpu.tenancy.models import PrincipalKind
from xgpu.tenancy.service import require_project_access

router = APIRouter(prefix="/plugins", tags=["plugins"])


def get_plugin_transport(request: Request) -> PluginTransport:
    transport = getattr(request.app.state, "plugin_transport", None)
    if transport is None:
        transport = HttpPluginTransport()
        request.app.state.plugin_transport = transport
    return transport


def get_policy_broker(request: Request) -> ToolPolicyBroker:
    broker = getattr(request.app.state, "policy_broker", None)
    if broker is None:
        broker = ToolPolicyBroker()
        request.app.state.policy_broker = broker
    return broker


def get_plugin_source(request: Request) -> PluginSource:
    source = getattr(request.app.state, "plugin_source", None)
    if source is None:
        settings = get_settings()
        source = GitHubPluginSource(settings.plugin_github_owners, token=settings.github_token)
        request.app.state.plugin_source = source
    return source


def _require_admin(principal: Principal) -> None:
    # A signed-in user carries every scope ("*"): only a token explicitly granted plugins:admin
    # (a PAT or service account) may manage plugins without being an admin.
    explicit_grant = principal.kind != PrincipalKind.USER and "plugins:admin" in principal.scopes
    if not (principal.is_admin or explicit_grant):
        raise HTTPException(status_code=403, detail="Admin or plugins:admin scope required")


class PluginRegisterSchema(BaseModel):
    manifest: dict[str, Any]
    base_url: str | None = Field(default=None, max_length=512)


class PluginInstallSchema(BaseModel):
    repo: str = Field(max_length=200, description="owner/xgpu-plugin-name on GitHub")
    ref: str | None = Field(default=None, max_length=200, description="Tag or branch; default the latest release")
    base_url: str | None = Field(default=None, max_length=512, description="Where the plugin service runs")


class PluginDisableSchema(BaseModel):
    cascade: bool = False


class PluginInstallationResponse(BaseModel):
    plugin_id: str
    name: str
    version: str
    kind: str
    tool_namespace: str
    base_url: str | None = None
    source_repo: str | None = None
    source_ref: str | None = None
    state: PluginState
    health_status: PluginHealthStatus
    last_health_check_at: datetime | None = None
    last_error: str | None = None
    catalog_revision: int
    requires: list[dict[str, Any]] = Field(default_factory=list)
    capabilities: list[dict[str, Any]] = Field(default_factory=list)
    operations: list[dict[str, Any]] = Field(default_factory=list)
    unmet_dependencies: list[dict[str, Any]] = Field(default_factory=list)
    enabled_dependents: list[str] = Field(default_factory=list)
    # The plugin's dashboard section (manifest ``ui``): accent, icon, sections of declarative pages.
    ui: dict[str, Any] | None = None


class CapabilityInvokeSchema(BaseModel):
    payload: dict[str, Any] = Field(default_factory=dict)
    caller_plugin_id: str | None = None
    project_id: int | None = None


class OperationSubmitSchema(BaseModel):
    operation_name: str = Field(min_length=3, max_length=128)
    input: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=128)
    project_id: int | None = None
    caller_plugin_id: str | None = None
    deadline_seconds: int | None = Field(default=None, ge=1, le=86400)
    approval_id: str | None = Field(default=None, max_length=128)
    target_revision: str = Field(default="", max_length=128)
    artifact_digest: str = Field(default="", max_length=128)


class ApprovalIssueSchema(BaseModel):
    plugin_id: str = Field(min_length=2, max_length=64)
    operation_name: str = Field(min_length=3, max_length=128)
    project_id: int | None = None
    input: dict[str, Any] = Field(default_factory=dict)
    target_revision: str = Field(default="", max_length=128)
    artifact_digest: str = Field(default="", max_length=128)
    reason: str = Field(default="operator_approved", max_length=256)
    ttl_seconds: int = Field(default=900, ge=1, le=86400)


class OperationCallbackSchema(BaseModel):
    status: OperationStatus | None = None
    progress: float | None = Field(default=None, ge=0.0, le=1.0)
    step: dict[str, Any] | None = None
    output: dict[str, Any] | None = None
    error: str | None = Field(default=None, max_length=10_000)
    logs_url: str | None = Field(default=None, max_length=512)
    artifacts: list[dict[str, Any]] | None = None


class OperationCancelSchema(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class PluginOperationResponse(BaseModel):
    id: str
    plugin_id: str
    operation_name: str
    idempotency_key: str | None = None
    actor_type: str
    actor_id: str
    caller_plugin_id: str | None = None
    project_id: int | None = None
    correlation_id: str | None = None
    status: OperationStatus
    mode: str
    cancel_semantics: str
    steps: list[dict[str, Any]] = Field(default_factory=list)
    progress: float = 0.0
    deadline_at: datetime | None = None
    input_payload: dict[str, Any] = Field(default_factory=dict)
    output_payload: dict[str, Any] | None = None
    error: str | None = None
    logs_url: str | None = None
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None

    model_config = {"from_attributes": True}


def _to_plugin_response(db: Session, row: PluginInstallation) -> PluginInstallationResponse:
    manifest = PluginManifest.model_validate(row.manifest)
    return PluginInstallationResponse(
        plugin_id=row.plugin_id,
        name=row.name,
        version=row.version,
        kind=row.kind,
        tool_namespace=row.tool_namespace,
        base_url=row.base_url,
        source_repo=row.source_repo,
        source_ref=row.source_ref,
        state=row.state,
        health_status=row.health_status,
        last_health_check_at=row.last_health_check_at,
        last_error=row.last_error,
        catalog_revision=row.catalog_revision,
        requires=[d.model_dump(mode="json") for d in manifest.requires],
        capabilities=[c.model_dump(mode="json") for c in manifest.capabilities],
        operations=[o.model_dump(mode="json") for o in manifest.operations],
        unmet_dependencies=check_dependencies_for_enable(db, manifest),
        enabled_dependents=find_enabled_dependents(db, row.plugin_id),
        ui=manifest.ui.model_dump(mode="json") if manifest.ui else None,
    )


# --- Plugin Registry & Lifecycle (PLG02) --------------------------------------------------------


@router.get("")
def list_plugins(
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    rows = db.query(PluginInstallation).order_by(PluginInstallation.plugin_id).all()
    return {
        "catalog_version": plugin_catalog_version(db),
        "items": [_to_plugin_response(db, row) for row in rows],
    }


def _update_available(row: PluginInstallation | None, release: PluginRelease, version: str) -> bool:
    """A newer contract version, or (installed from this repository) a different release tag.

    The manifest version is the contract version and usually stays put across releases, so for a
    plugin installed from GitHub the release tag decides; a hand-registered one only compares versions.
    """
    if row is None:
        return False
    if row.version != version:
        return True
    return row.source_repo == release.repo and row.source_ref != release.ref


def _available_entry(release: PluginRelease, installed: dict[str, PluginInstallation]) -> dict[str, Any]:
    manifest = release.manifest
    plugin_id = str(manifest.get("id", ""))
    row = installed.get(plugin_id)
    version = str(manifest.get("version", ""))
    return {
        "repo": release.repo,
        "ref": release.ref,
        "is_release": release.is_release,
        "url": release.url,
        "plugin_id": plugin_id,
        "name": manifest.get("name", plugin_id),
        "version": version,
        "kind": manifest.get("kind"),
        "description": manifest.get("description"),
        "accent": manifest["ui"].get("accent") if isinstance(manifest.get("ui"), dict) else None,
        "installed_version": row.version if row else None,
        "installed_ref": row.source_ref if row else None,
        "state": row.state if row else None,
        "update_available": _update_available(row, release, version),
    }


@router.get("/available")
def api_available_plugins(
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    source: PluginSource = Depends(get_plugin_source),
):
    """Plugins offered for install: the newest release of each GitHub ``xgpu-plugin-*`` repository."""
    _require_admin(principal)
    try:
        releases = source.releases()
    except PluginSourceError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    installed = {row.plugin_id: row for row in db.query(PluginInstallation).all()}
    return {"items": [_available_entry(release, installed) for release in releases]}


@router.post("/install", response_model=PluginInstallationResponse, status_code=201)
def api_install_plugin(
    data: PluginInstallSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    source: PluginSource = Depends(get_plugin_source),
):
    """Register (or upgrade to) the manifest of an offered GitHub plugin release."""
    _require_admin(principal)
    try:
        release = source.release(data.repo, data.ref)
    except PluginSourceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    row = register_plugin(
        db,
        release.manifest,
        base_url=data.base_url,
        actor=(principal.kind.value, str(principal.actor_id)),
        source=(release.repo, release.ref),
    )
    db.commit()
    db.refresh(row)
    return _to_plugin_response(db, row)


@router.post("/register", response_model=PluginInstallationResponse, status_code=201)
def api_register_plugin(
    data: PluginRegisterSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    _require_admin(principal)
    row = register_plugin(
        db,
        data.manifest,
        base_url=data.base_url,
        actor=(principal.kind.value, str(principal.actor_id)),
    )
    db.commit()
    db.refresh(row)
    return _to_plugin_response(db, row)


# --- Digest-Bound Operator Approvals (SEC04) ----------------------------------------------------


@router.post("/approvals", status_code=201)
def api_issue_approval(
    data: ApprovalIssueSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    broker: ToolPolicyBroker = Depends(get_policy_broker),
):
    """Issue a single-use cryptographic approval bound to the exact operation, arguments, revision, and digest."""
    if data.project_id is not None:
        require_project_access(db, principal, data.project_id, write=True)
    elif not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin or project write access required to issue approvals")
    grant = broker.approvals.issue(
        plugin_id=data.plugin_id,
        operation_name=data.operation_name,
        project_id=data.project_id,
        input_payload=data.input,
        approved_by_actor=f"{principal.kind.value}:{principal.actor_id}",
        reason=data.reason,
        target_revision=data.target_revision,
        artifact_digest=data.artifact_digest,
        ttl_seconds=data.ttl_seconds,
    )
    from xgpu.audit.service import record_audit

    record_audit(
        db,
        actor=(principal.kind.value, str(principal.actor_id)),
        action="plugin.approval.issued",
        resource_type="plugin_approval",
        resource_id=grant.approval_id,
        project_id=data.project_id,
        after={
            "plugin_id": grant.plugin_id,
            "operation_name": grant.operation_name,
            "digest": grant.digest,
            "expires_at": grant.expires_at.isoformat(),
        },
    )
    db.commit()
    return {
        "approval_id": grant.approval_id,
        "digest": grant.digest,
        "plugin_id": grant.plugin_id,
        "operation_name": grant.operation_name,
        "project_id": grant.project_id,
        "expires_at": grant.expires_at.isoformat(),
    }


# --- Unified Plugin Operations (PLG04) — registered BEFORE /{plugin_id} wildcard ----------------


@router.post("/operations", response_model=PluginOperationResponse)
def api_submit_operation(
    data: OperationSubmitSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    transport: PluginTransport = Depends(get_plugin_transport),
    broker: ToolPolicyBroker = Depends(get_policy_broker),
):
    record, _created = submit_operation(
        db,
        principal,
        operation_name=data.operation_name,
        input_payload=data.input,
        transport=transport,
        idempotency_key=data.idempotency_key,
        project_id=data.project_id,
        caller_plugin_id=data.caller_plugin_id,
        deadline_seconds=data.deadline_seconds,
        policy_broker=broker,
        approval_id=data.approval_id,
        target_revision=data.target_revision,
        artifact_digest=data.artifact_digest,
    )
    db.commit()
    db.refresh(record)
    return PluginOperationResponse.model_validate(record)


@router.get("/operations")
def api_list_operations(
    plugin_id: str | None = None,
    project_id: int | None = None,
    status: OperationStatus | None = None,
    limit: int = 50,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    q = db.query(PluginOperation)
    if plugin_id:
        q = q.filter(PluginOperation.plugin_id == plugin_id)
    if status:
        q = q.filter(PluginOperation.status == status)
    if project_id is not None:
        require_project_access(db, principal, project_id, write=False)
        q = q.filter(PluginOperation.project_id == project_id)
    elif not principal.is_admin:
        if principal.project_id is not None:
            q = q.filter(PluginOperation.project_id == principal.project_id)
        else:
            q = q.filter(PluginOperation.actor_id == str(principal.actor_id))
    rows = q.order_by(PluginOperation.created_at.desc()).limit(max(1, min(limit, 200))).all()
    return {"items": [PluginOperationResponse.model_validate(r) for r in rows]}


@router.get("/operations/{operation_id}", response_model=PluginOperationResponse)
def api_get_operation(
    operation_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    op = db.get(PluginOperation, operation_id)
    if op is None:
        raise HTTPException(status_code=404, detail="Plugin operation not found")
    if op.project_id is not None:
        require_project_access(db, principal, op.project_id, write=False)
    elif not principal.is_admin and op.actor_id != str(principal.actor_id):
        raise HTTPException(status_code=403, detail="Not enough permissions for this operation")
    return PluginOperationResponse.model_validate(op)


@router.post("/operations/{operation_id}/cancel", response_model=PluginOperationResponse)
def api_cancel_operation(
    operation_id: str,
    data: OperationCancelSchema = OperationCancelSchema(),
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    op = cancel_operation(db, principal, operation_id, reason=data.reason)
    db.commit()
    db.refresh(op)
    return PluginOperationResponse.model_validate(op)


@router.post("/operations/{operation_id}/callback", response_model=PluginOperationResponse)
def api_operation_callback(
    operation_id: str,
    data: OperationCallbackSchema,
    request: Request,
    db: Session = Depends(get_db),
):
    """Authenticated plugin callback reporting progress/steps/completion for an async operation (PLG04)."""
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    op = db.get(PluginOperation, operation_id)
    if op is None:
        raise HTTPException(status_code=404, detail="Plugin operation not found")
    try:
        verify_delegation_token(token, expected_audience=op.plugin_id, expected_project_id=op.project_id)
    except DelegationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    updated = update_operation_callback(
        db,
        operation_id=operation_id,
        plugin_id=op.plugin_id,
        status=data.status,
        progress=data.progress,
        step=data.step,
        output=data.output,
        error=data.error,
        logs_url=data.logs_url,
        artifacts=data.artifacts,
    )
    db.commit()
    db.refresh(updated)
    return PluginOperationResponse.model_validate(updated)


# --- Single Plugin Routes (PLG02 & PLG03) -------------------------------------------------------


@router.get("/{plugin_id}", response_model=PluginInstallationResponse)
def api_get_plugin(
    plugin_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    return _to_plugin_response(db, get_installation_or_404(db, plugin_id))


@router.get("/{plugin_id}/impact")
def api_plugin_disable_impact(
    plugin_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    row = get_installation_or_404(db, plugin_id)
    dependents = find_enabled_dependents(db, plugin_id)
    return {
        "plugin_id": row.plugin_id,
        "state": row.state.value,
        "enabled_dependents": dependents,
        "can_disable_without_cascade": len(dependents) == 0,
    }


@router.post("/{plugin_id}/enable", response_model=PluginInstallationResponse)
def api_enable_plugin(
    plugin_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    _require_admin(principal)
    row = enable_plugin(db, plugin_id, actor=(principal.kind.value, str(principal.actor_id)))
    db.commit()
    db.refresh(row)
    return _to_plugin_response(db, row)


@router.post("/{plugin_id}/disable")
def api_disable_plugin(
    plugin_id: str,
    data: PluginDisableSchema = PluginDisableSchema(),
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    _require_admin(principal)
    row, cascaded = disable_plugin(
        db,
        plugin_id,
        actor=(principal.kind.value, str(principal.actor_id)),
        cascade=data.cascade,
    )
    db.commit()
    db.refresh(row)
    return {"plugin": _to_plugin_response(db, row), "cascaded_dependents": cascaded}


@router.post("/{plugin_id}/health-check", response_model=PluginInstallationResponse)
def api_health_check_plugin(
    plugin_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    transport: PluginTransport = Depends(get_plugin_transport),
):
    row = check_plugin_health(db, plugin_id, transport)
    db.commit()
    db.refresh(row)
    return _to_plugin_response(db, row)


@router.post("/{plugin_id}/capabilities/{capability_name}")
def api_invoke_capability(
    plugin_id: str,
    capability_name: str,
    data: CapabilityInvokeSchema,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    transport: PluginTransport = Depends(get_plugin_transport),
):
    """Invoke a named capability on an ENABLED plugin with bounded delegation & scope checks (PLG03)."""
    res = invoke_plugin_capability(
        db,
        principal,
        target_plugin_id=plugin_id,
        capability_name=capability_name,
        payload=data.payload,
        transport=transport,
        caller_plugin_id=data.caller_plugin_id,
        project_id=data.project_id,
    )
    db.commit()
    return res
