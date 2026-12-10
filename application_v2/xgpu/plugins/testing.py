"""Minimal Terraform-free reference test plugin and operation port (PLG01).

Exercises the plugin contract v1 (manifest, scopes, idempotency key, sync/async operations)
without external infrastructure, serving as the reference Ports & Adapters template for
future out-of-process plugins (xgpu-infra, xgpu-harness).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from xgpu.plugins.contract import (
    CORE_API_VERSION,
    CapabilityExport,
    DataOwner,
    DataOwnershipRule,
    OperationDeclaration,
    OperationMode,
    PluginKind,
    PluginManifest,
)
from xgpu.plugins.validation import validate_manifest


class PluginAuthorizationError(PermissionError):
    """Raised when an invocation lacks one or more scopes declared by the operation."""


class UnknownOperationError(KeyError):
    """Raised when invoking an operation not declared in the plugin manifest."""


@dataclass(frozen=True)
class OperationInvocation:
    """Typed invocation envelope passed from core to a plugin operation port."""

    operation: str
    payload: dict[str, Any]
    actor_id: str
    project_id: str
    granted_scopes: frozenset[str]
    idempotency_key: str | None = None
    correlation_id: str = ""


@dataclass(frozen=True)
class OperationResult:
    """Typed result returned by a plugin operation port."""

    operation: str
    status: str  # "SUCCEEDED" | "ACCEPTED"
    output: dict[str, Any]
    operation_id: str | None = None
    replayed: bool = False


class PluginOperationPort(Protocol):
    """Port implemented by any plugin adapter (HTTP/RPC client or in-memory test double)."""

    @property
    def manifest(self) -> PluginManifest: ...

    def invoke(self, invocation: OperationInvocation) -> OperationResult: ...


def build_echo_test_manifest() -> PluginManifest:
    """Canonical manifest for the minimal Terraform-free reference test plugin."""
    return PluginManifest(
        id="xgpu-test-echo",
        name="XGPU Echo Test Plugin",
        version="1.0.0",
        kind=PluginKind.INTEGRATION,
        repository="TBS093A/render-app-backend",
        core_api_range=">=2.0.0,<3.0.0",
        tool_namespace="echo",
        scopes=("echo:read", "echo:run"),
        capabilities=(
            CapabilityExport(
                name="echo.diagnostics",
                version="1.0.0",
                description="Lightweight diagnostic ping and echo operations without external infra.",
                required_scopes=("echo:read",),
            ),
        ),
        operations=(
            OperationDeclaration(
                name="echo.ping",
                summary="Check plugin liveness and return actor/project context",
                mode=OperationMode.SYNC,
                mutating=False,
                idempotent=True,
                default_deadline_seconds=10,
                required_scopes=("echo:read",),
                input_schema={
                    "type": "object",
                    "properties": {"message": {"type": "string"}},
                    "additionalProperties": False,
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "message": {"type": "string"},
                        "actor_id": {"type": "string"},
                        "project_id": {"type": "string"},
                    },
                    "required": ["message", "actor_id", "project_id"],
                },
            ),
            OperationDeclaration(
                name="echo.simulate_job",
                summary="Start an idempotent synthetic async operation without Terraform",
                mode=OperationMode.ASYNC,
                mutating=True,
                idempotent=True,
                default_deadline_seconds=60,
                required_scopes=("echo:run",),
                input_schema={
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                    "additionalProperties": False,
                },
                output_schema={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "accepted": {"type": "boolean"},
                    },
                    "required": ["target", "accepted"],
                },
            ),
        ),
        data_ownership=(
            DataOwnershipRule(
                resource="echo_operations",
                owner=DataOwner.PLUGIN_DB,
                sync_via="internal",
                notes="In-memory synthetic operation log used solely for contract tests.",
            ),
        ),
    )


@dataclass
class InMemoryTestPlugin:
    """Small Terraform-free test plugin verifying the PLG01 contract end to end."""

    _manifest: PluginManifest = field(default_factory=build_echo_test_manifest)
    _idempotency_cache: dict[tuple[str, str, str], OperationResult] = field(default_factory=dict)
    _seq: int = 0

    def __post_init__(self) -> None:
        issues = validate_manifest(self._manifest, core_api_version=CORE_API_VERSION)
        if issues:
            raise ValueError(f"Invalid test plugin manifest: {issues}")
        self._ops = {op.name: op for op in self._manifest.operations}

    @property
    def manifest(self) -> PluginManifest:
        return self._manifest

    def invoke(self, invocation: OperationInvocation) -> OperationResult:
        op = self._ops.get(invocation.operation)
        if op is None:
            raise UnknownOperationError(f"Operation {invocation.operation!r} is not declared by {self._manifest.id!r}")

        missing_scopes = set(op.required_scopes) - set(invocation.granted_scopes)
        if missing_scopes:
            raise PluginAuthorizationError(
                f"Missing required scopes for {op.name!r}: {sorted(missing_scopes)}"
            )

        if invocation.idempotency_key:
            cache_key = (invocation.project_id, op.name, invocation.idempotency_key)
            cached = self._idempotency_cache.get(cache_key)
            if cached is not None:
                return OperationResult(
                    operation=cached.operation,
                    status=cached.status,
                    output=cached.output,
                    operation_id=cached.operation_id,
                    replayed=True,
                )

        if op.name == "echo.ping":
            result = OperationResult(
                operation=op.name,
                status="SUCCEEDED",
                output={
                    "message": str(invocation.payload.get("message", "pong")),
                    "actor_id": invocation.actor_id,
                    "project_id": invocation.project_id,
                },
            )
        elif op.name == "echo.simulate_job":
            target = invocation.payload.get("target")
            if not isinstance(target, str) or not target.strip():
                raise ValueError("echo.simulate_job requires a non-empty string 'target'")
            self._seq += 1
            result = OperationResult(
                operation=op.name,
                status="ACCEPTED",
                operation_id=f"echo-op-{self._seq}",
                output={"target": target.strip(), "accepted": True},
            )
        else:
            raise UnknownOperationError(f"No handler bound for {op.name!r}")

        if invocation.idempotency_key:
            self._idempotency_cache[(invocation.project_id, op.name, invocation.idempotency_key)] = result
        return result
