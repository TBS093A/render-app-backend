"""Unified Core MCP endpoint aggregating typed operations of all ENABLED plugins (PLG05, ADR A03).

Design invariants:
- Single endpoint ``POST /mcp`` (JSON-RPC 2.0) + ``GET /mcp/tools`` introspection.
- Thin adapter over the EXACT same ``PluginOperation`` service used by REST & UI (no duplicate logic).
- Dynamic tool catalog: only ``ENABLED`` plugins appear, filtered to the caller's granted scopes.
- Zero trust of cached ``tools/list``: every ``tools/call`` re-validates plugin state, scopes,
  project access, and input schema.
- Long-running (async) operations immediately return ``operation_id``, ``status``, and ``poll_url``.
- Never exports raw shell, raw SQL, or raw tfstate.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.db import get_db
from xgpu.plugins.api import get_plugin_transport, get_policy_broker
from xgpu.plugins.contract import CORE_API_VERSION, OperationMode, PluginManifest
from xgpu.plugins.models import PluginInstallation, PluginState
from xgpu.plugins.operations import submit_operation
from xgpu.plugins.registry import plugin_catalog_version
from xgpu.plugins.transport import PluginTransport
from xgpu.security.policy_broker import ToolPolicyBroker

MCP_PROTOCOL_VERSION = "2025-03-26"

router = APIRouter(prefix="/mcp", tags=["mcp"])


class JsonRpcRequest(BaseModel):
    jsonrpc: str = "2.0"
    id: str | int | None = None
    method: str = Field(min_length=1, max_length=128)
    params: dict[str, Any] = Field(default_factory=dict)


def _rpc_ok(req_id: str | int | None, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: str | int | None, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def list_authorized_tools(db: Session, principal: Principal) -> list[dict[str, Any]]:
    """Build the scoped MCP tool catalog across all currently ENABLED plugins (PLG05)."""
    enabled_plugins = (
        db.query(PluginInstallation)
        .filter(PluginInstallation.state == PluginState.ENABLED)
        .order_by(PluginInstallation.plugin_id)
        .all()
    )
    tools: list[dict[str, Any]] = []
    for row in enabled_plugins:
        manifest = PluginManifest.model_validate(row.manifest)
        for op in manifest.operations:
            if not all(principal.has_scope(scope) for scope in op.required_scopes):
                continue
            tools.append(
                {
                    "name": op.name,
                    "description": op.description or op.summary,
                    "inputSchema": op.input_schema,
                    "outputSchema": op.output_schema,
                    "annotations": {
                        "plugin_id": row.plugin_id,
                        "plugin_version": row.version,
                        "mode": op.mode.value,
                        "mutating": op.mutating,
                        "approval_required": op.approval_required,
                        "idempotent": op.idempotent,
                        "required_scopes": list(op.required_scopes),
                    },
                }
            )
    return tools


@router.get("/tools")
def get_mcp_tools(
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Convenience REST view of the caller's scoped MCP tool catalog."""
    return {
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "catalogVersion": plugin_catalog_version(db),
        "tools": list_authorized_tools(db, principal),
    }


@router.post("")
def mcp_jsonrpc_endpoint(
    body: JsonRpcRequest,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
    transport: PluginTransport = Depends(get_plugin_transport),
    broker: ToolPolicyBroker = Depends(get_policy_broker),
):
    """Single Core MCP JSON-RPC 2.0 endpoint (``initialize``, ``tools/list``, ``tools/call``)."""
    method = body.method
    if method == "initialize":
        return _rpc_ok(
            body.id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {
                    "name": "xgpu-core-mcp",
                    "version": CORE_API_VERSION,
                    "catalogVersion": plugin_catalog_version(db),
                },
            },
        )

    if method == "tools/list":
        return _rpc_ok(
            body.id,
            {
                "catalogVersion": plugin_catalog_version(db),
                "tools": list_authorized_tools(db, principal),
            },
        )

    if method == "tools/call":
        tool_name = str(body.params.get("name") or "")
        arguments = body.params.get("arguments")
        if arguments is None:
            arguments = {}
        if not tool_name:
            return _rpc_error(body.id, -32602, "Missing required parameter 'name'")
        if not isinstance(arguments, dict):
            return _rpc_error(body.id, -32602, "Parameter 'arguments' must be an object")

        idempotency_key = body.params.get("idempotency_key") or body.params.get("idempotencyKey")
        project_id = body.params.get("project_id")
        approval_id = body.params.get("approval_id") or body.params.get("approvalId")
        target_revision = str(body.params.get("target_revision") or "")
        artifact_digest = str(body.params.get("artifact_digest") or "")
        try:
            op, _created = submit_operation(
                db,
                principal,
                operation_name=tool_name,
                input_payload=arguments,
                transport=transport,
                idempotency_key=str(idempotency_key) if idempotency_key else None,
                project_id=int(project_id) if project_id is not None else None,
                policy_broker=broker,
                approval_id=str(approval_id) if approval_id else None,
                target_revision=target_revision,
                artifact_digest=artifact_digest,
            )
            db.commit()
            db.refresh(op)
        except HTTPException as exc:
            db.rollback()
            rpc_code = -32003 if exc.status_code == 403 else (-32004 if exc.status_code == 404 else -32000)
            return _rpc_error(body.id, rpc_code, str(exc.detail), data={"http_status": exc.status_code})

        structured: dict[str, Any] = {
            "operation_id": op.id,
            "plugin_id": op.plugin_id,
            "operation_name": op.operation_name,
            "mode": op.mode,
            "status": op.status.value,
            "poll_url": f"/plugins/operations/{op.id}",
        }
        if op.mode == OperationMode.SYNC.value and op.output_payload is not None:
            structured["output"] = op.output_payload
        if op.error:
            structured["error"] = op.error

        return _rpc_ok(
            body.id,
            {
                "isError": op.status.value == "FAILED",
                "structuredContent": structured,
                "content": [{"type": "text", "text": f"{op.operation_name}: {op.status.value} (operation_id={op.id})"}],
            },
        )

    return _rpc_error(body.id, -32601, f"Method not found: {method}")
