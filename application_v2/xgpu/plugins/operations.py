"""Unified Plugin Operations and Bounded Capability Invocation service (PLG03 + PLG04).

Shared by REST, UI, and MCP (ADR A03):
- Every invocation validates plugin ENABLED status, required scopes, project access, and schema.
- Capability invocations between plugins enforce explicit scope intersection (PLG03): declaring a
  dependency on ``xgpu-infra`` NEVER grants ``infra:destroy`` or any scope absent from the actor!
- Async operations are durable, idempotent by ``(project_id, plugin_id, operation_name, idempotency_key)``,
  have explicit deadlines and cancel semantics, and emit outbox + audit events (PLG04, G05).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.audit.context import get_request_id
from xgpu.audit.service import record_audit
from xgpu.auth.principal import Principal
from xgpu.events.outbox import emit
from xgpu.plugins.contract import OperationDeclaration, OperationMode, PluginManifest
from xgpu.plugins.delegation import bound_scopes, issue_delegation_token
from xgpu.plugins.models import (
    OPERATION_TERMINAL,
    OperationStatus,
    PluginInstallation,
    PluginOperation,
    PluginState,
)
from xgpu.plugins.registry import PLUGINS_TOPIC, get_installation_or_404
from xgpu.plugins.transport import PluginTransport
from xgpu.tenancy.service import require_project_access


def _principal_has_all_scopes(principal: Principal, required: tuple[str, ...]) -> bool:
    return all(principal.has_scope(scope) for scope in required)


def _validate_input_schema(op: OperationDeclaration, payload: dict[str, Any]) -> None:
    """Lightweight deterministic validation of JSON Schema ``required`` fields and ``type: object``."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Operation input must be a JSON object")
    schema = op.input_schema or {}
    required_fields = schema.get("required") or []
    missing = [field for field in required_fields if field not in payload]
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"Missing required input field(s) for {op.name}: {', '.join(missing)}",
        )


def resolve_enabled_operation(db: Session, operation_name: str) -> tuple[PluginInstallation, OperationDeclaration]:
    """Locate an operation across currently ENABLED plugins; distinguishes missing vs disabled/degraded."""
    rows = db.query(PluginInstallation).all()
    for row in rows:
        manifest = PluginManifest.model_validate(row.manifest)
        for op in manifest.operations:
            if op.name == operation_name:
                if row.state == PluginState.DEGRADED:
                    raise HTTPException(
                        status_code=503,
                        detail=f"Plugin {row.plugin_id!r} is DEGRADED: {row.last_error or 'unhealthy'}",
                    )
                if row.state != PluginState.ENABLED:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Plugin {row.plugin_id!r} is {row.state.value} (must be ENABLED)",
                    )
                return row, op
    raise HTTPException(status_code=404, detail=f"Operation {operation_name!r} is not provided by any installed plugin")


def submit_operation(
    db: Session,
    principal: Principal,
    *,
    operation_name: str,
    input_payload: dict[str, Any],
    transport: PluginTransport,
    idempotency_key: str | None = None,
    project_id: int | None = None,
    caller_plugin_id: str | None = None,
    deadline_seconds: int | None = None,
    policy_broker: Any | None = None,
    approval_id: str | None = None,
    target_revision: str = "",
    artifact_digest: str = "",
    now: datetime | None = None,
) -> tuple[PluginOperation, bool]:
    """Submit a typed plugin operation (sync or async), enforcing scopes, project isolation, approval digest, and idempotency.

    Returns ``(operation, created)`` where ``created=False`` indicates an idempotent replay.
    """
    now = now or datetime.utcnow()
    row, op = resolve_enabled_operation(db, operation_name)

    effective_project_id = project_id if project_id is not None else principal.project_id

    if policy_broker is not None:
        decision = policy_broker.authorize_action(
            principal=principal,
            plugin_id=row.plugin_id,
            operation_name=op.name,
            required_scopes=op.required_scopes,
            mutating=op.mutating,
            approval_required=op.approval_required,
            project_id=effective_project_id,
            input_payload=input_payload,
            approval_id=approval_id,
            target_revision=target_revision,
            artifact_digest=artifact_digest,
        )
        if not decision.allowed:
            raise HTTPException(status_code=403, detail=decision.reason)
    elif not _principal_has_all_scopes(principal, op.required_scopes):
        raise HTTPException(
            status_code=403,
            detail=f"Missing required scope(s) for {op.name}: {', '.join(op.required_scopes)}",
        )
    elif op.approval_required:
        raise HTTPException(
            status_code=403,
            detail=f"Operation {op.name!r} requires explicit digest-bound operator approval",
        )

    if effective_project_id is not None:
        require_project_access(db, principal, effective_project_id, write=op.mutating)

    if op.admission_required:
        from xgpu.admission.service import verify_dispatch_admission

        if effective_project_id is None:
            raise HTTPException(
                status_code=403,
                detail=f"Operation {op.name!r} requires a project_id for digest-pinned admission verification",
            )
        digest = artifact_digest or str(input_payload.get("artifact_digest") or "")
        verify_dispatch_admission(
            db,
            project_id=effective_project_id,
            artifact_digest=digest,
            commit_sha=input_payload.get("commit_sha") or (target_revision or None),
            adapter_version=input_payload.get("adapter_version"),
            runtime_profile=str(input_payload.get("runtime_profile") or "untrusted_workload"),
            dependency_digest=input_payload.get("dependency_digest"),
            registry_ref=input_payload.get("registry_ref"),
            now=now,
        )

    _validate_input_schema(op, input_payload)

    # Idempotency check (PLG04): same (project_id, plugin_id, operation_name, idempotency_key) -> single op
    if idempotency_key:
        q = db.query(PluginOperation).filter(
            PluginOperation.plugin_id == row.plugin_id,
            PluginOperation.operation_name == op.name,
            PluginOperation.idempotency_key == idempotency_key,
        )
        if effective_project_id is None:
            q = q.filter(PluginOperation.project_id.is_(None))
        else:
            q = q.filter(PluginOperation.project_id == effective_project_id)
        existing = q.first()
        if existing is not None:
            return existing, False

    correlation_id = get_request_id() or ""
    effective_deadline = deadline_seconds or op.default_deadline_seconds
    record = PluginOperation(
        plugin_id=row.plugin_id,
        operation_name=op.name,
        idempotency_key=idempotency_key,
        actor_type=principal.kind.value,
        actor_id=str(principal.actor_id),
        caller_plugin_id=caller_plugin_id,
        project_id=effective_project_id,
        correlation_id=correlation_id,
        status=OperationStatus.PENDING,
        mode=op.mode.value,
        cancel_semantics="best_effort_no_auto_rollback" if op.mutating else "immediate_stop",
        steps=[{"name": "accepted", "status": "SUCCEEDED", "at": now.isoformat()}],
        progress=0.0,
        deadline_at=now + timedelta(seconds=effective_deadline),
        input_payload=dict(input_payload),
        artifacts=[],
        created_at=now,
        updated_at=now,
    )
    db.add(record)
    db.flush()

    delegated_scopes = bound_scopes(principal.scopes, op.required_scopes)
    token = issue_delegation_token(
        audience=row.plugin_id,
        actor_type=principal.kind.value,
        actor_id=str(principal.actor_id),
        caller_plugin_id=caller_plugin_id,
        project_id=effective_project_id,
        scopes=delegated_scopes,
        correlation_id=correlation_id,
        ttl_seconds=60,
    )

    if row.base_url:
        exec_res = transport.execute_operation(
            row.base_url,
            operation_id=record.id,
            operation_name=op.name,
            payload=dict(input_payload),
            delegation_token=token,
            correlation_id=correlation_id,
        )
        if exec_res.steps:
            record.steps = [*record.steps, *exec_res.steps]
        record.progress = max(0.0, min(1.0, float(exec_res.progress)))
        record.logs_url = exec_res.logs_url
        if exec_res.artifacts:
            record.artifacts = list(exec_res.artifacts)
        if exec_res.status == "SUCCEEDED":
            record.status = OperationStatus.SUCCEEDED
            record.output_payload = exec_res.output
            record.progress = 1.0
            record.finished_at = now
        elif exec_res.status == "FAILED":
            record.status = OperationStatus.FAILED
            record.error = exec_res.error or "Plugin operation failed"
            record.finished_at = now
        else:
            record.status = OperationStatus.RUNNING
    else:
        record.status = OperationStatus.SUCCEEDED if op.mode == OperationMode.SYNC else OperationStatus.RUNNING
        if record.status == OperationStatus.SUCCEEDED:
            record.output_payload = {"ok": True}
            record.progress = 1.0
            record.finished_at = now

    record.updated_at = now
    emit(
        db,
        PLUGINS_TOPIC,
        f"plugin.operation.{record.status.value.lower()}",
        operation_id=record.id,
        plugin_id=record.plugin_id,
        operation_name=record.operation_name,
        project_id=record.project_id,
        correlation_id=correlation_id,
    )
    record_audit(
        db,
        actor=(principal.kind.value, str(principal.actor_id)),
        action=f"plugin.operation.{op.name}",
        resource_type="plugin_operation",
        resource_id=record.id,
        project_id=effective_project_id,
        after={
            "plugin_id": record.plugin_id,
            "status": record.status.value,
            "caller_plugin_id": caller_plugin_id,
            "idempotency_key": idempotency_key,
        },
        now=now,
    )
    return record, True


def update_operation_callback(
    db: Session,
    *,
    operation_id: str,
    plugin_id: str,
    status: OperationStatus | None = None,
    progress: float | None = None,
    step: dict[str, Any] | None = None,
    output: dict[str, Any] | None = None,
    error: str | None = None,
    logs_url: str | None = None,
    artifacts: list[dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> PluginOperation:
    """Apply progress or terminal update from the owning plugin; terminal states are immutable (PLG04)."""
    now = now or datetime.utcnow()
    op = db.get(PluginOperation, operation_id)
    if op is None or op.plugin_id != plugin_id:
        raise HTTPException(status_code=404, detail="Plugin operation not found")
    if op.status in OPERATION_TERMINAL:
        raise HTTPException(status_code=409, detail=f"Operation is already terminal ({op.status.value})")
    if step:
        op.steps = [*(op.steps or []), {**step, "at": now.isoformat()}]
    if progress is not None:
        op.progress = max(0.0, min(1.0, float(progress)))
    if logs_url is not None:
        op.logs_url = logs_url
    if artifacts is not None:
        op.artifacts = list(artifacts)
    if output is not None:
        op.output_payload = output
    if error is not None:
        op.error = error
    if status is not None:
        op.status = status
        if status in OPERATION_TERMINAL:
            op.finished_at = now
            if status == OperationStatus.SUCCEEDED:
                op.progress = 1.0
    op.updated_at = now
    emit(
        db,
        PLUGINS_TOPIC,
        f"plugin.operation.{op.status.value.lower()}",
        operation_id=op.id,
        plugin_id=op.plugin_id,
        operation_name=op.operation_name,
        status=op.status.value,
    )
    return op


def cancel_operation(
    db: Session,
    principal: Principal,
    operation_id: str,
    *,
    reason: str | None = None,
    now: datetime | None = None,
) -> PluginOperation:
    """Cancel an in-flight operation with explicit per-executor cancel semantics (PLG04)."""
    now = now or datetime.utcnow()
    op = db.get(PluginOperation, operation_id)
    if op is None:
        raise HTTPException(status_code=404, detail="Plugin operation not found")
    if op.project_id is not None:
        require_project_access(db, principal, op.project_id, write=True)
    if op.status in OPERATION_TERMINAL:
        return op
    op.status = OperationStatus.CANCELLED
    op.error = reason or f"Cancelled by operator (cancel_semantics={op.cancel_semantics})"
    op.finished_at = now
    op.updated_at = now
    op.steps = [
        *(op.steps or []),
        {"name": "cancelled", "status": "CANCELLED", "detail": op.error, "at": now.isoformat()},
    ]
    emit(db, PLUGINS_TOPIC, "plugin.operation.cancelled", operation_id=op.id, plugin_id=op.plugin_id)
    record_audit(
        db,
        actor=(principal.kind.value, str(principal.actor_id)),
        action="plugin.operation.cancelled",
        resource_type="plugin_operation",
        resource_id=op.id,
        project_id=op.project_id,
        after={"status": op.status.value, "cancel_semantics": op.cancel_semantics},
        now=now,
    )
    return op


def invoke_plugin_capability(
    db: Session,
    principal: Principal,
    *,
    target_plugin_id: str,
    capability_name: str,
    payload: dict[str, Any],
    transport: PluginTransport,
    caller_plugin_id: str | None = None,
    project_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Authenticated capability call from core or dependent plugin with strict bounded delegation (PLG03).

    - If ``caller_plugin_id`` is provided, verifies the caller declared ``target_plugin_id`` AND
      ``capability_name`` in its ``requires`` (ADR A04: dependency alone NEVER grants scopes!).
    - Always requires the initiating ``principal`` to hold EVERY scope listed on the capability.
    """
    now = now or datetime.utcnow()
    target = get_installation_or_404(db, target_plugin_id)
    if target.state != PluginState.ENABLED:
        raise HTTPException(status_code=409, detail=f"Target plugin {target_plugin_id!r} is {target.state.value}")

    target_manifest = PluginManifest.model_validate(target.manifest)
    cap = next((c for c in target_manifest.capabilities if c.name == capability_name), None)
    if cap is None:
        raise HTTPException(
            status_code=404,
            detail=f"Plugin {target_plugin_id!r} does not export capability {capability_name!r}",
        )

    if caller_plugin_id is not None:
        caller = get_installation_or_404(db, caller_plugin_id)
        if caller.state != PluginState.ENABLED:
            raise HTTPException(status_code=409, detail=f"Caller plugin {caller_plugin_id!r} is {caller.state.value}")
        caller_manifest = PluginManifest.model_validate(caller.manifest)
        dep = next((d for d in caller_manifest.requires if d.plugin_id == target_plugin_id), None)
        if dep is None or capability_name not in dep.required_capabilities:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Plugin {caller_plugin_id!r} is not authorized to invoke capability "
                    f"{capability_name!r} on {target_plugin_id!r}"
                ),
            )

    if cap.required_scopes and not _principal_has_all_scopes(principal, cap.required_scopes):
        raise HTTPException(
            status_code=403,
            detail=f"Missing required scope(s) for capability {capability_name!r}: {', '.join(cap.required_scopes)}",
        )

    effective_project_id = project_id if project_id is not None else principal.project_id
    if effective_project_id is not None:
        require_project_access(db, principal, effective_project_id, write=False)

    correlation_id = get_request_id() or ""
    delegated_scopes = bound_scopes(principal.scopes, cap.required_scopes)
    token = issue_delegation_token(
        audience=target.plugin_id,
        actor_type=principal.kind.value,
        actor_id=str(principal.actor_id),
        caller_plugin_id=caller_plugin_id,
        project_id=effective_project_id,
        scopes=delegated_scopes,
        correlation_id=correlation_id,
        ttl_seconds=60,
    )

    result = (
        transport.invoke_capability(
            target.base_url,
            capability_name=capability_name,
            payload=dict(payload),
            delegation_token=token,
            correlation_id=correlation_id,
        )
        if target.base_url
        else {"capability": capability_name, "ok": True}
    )

    record_audit(
        db,
        actor=(principal.kind.value, str(principal.actor_id)),
        action=f"plugin.capability.{capability_name}",
        resource_type="plugin",
        resource_id=target.plugin_id,
        project_id=effective_project_id,
        after={
            "caller_plugin_id": caller_plugin_id,
            "delegated_scopes": list(delegated_scopes),
            "correlation_id": correlation_id,
        },
        now=now,
    )
    return {
        "target_plugin_id": target.plugin_id,
        "capability": capability_name,
        "caller_plugin_id": caller_plugin_id,
        "correlation_id": correlation_id,
        "result": result,
    }
