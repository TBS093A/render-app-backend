"""Minimal plugin contract v1 (PLG01).

Encodes the agreed architectural boundaries:
- A01: Small core + independent out-of-process integration plugins (never load untrusted code into API).
- A02: Two extension forms: in-process Workload strategies vs out-of-process integration services.
- A03: Single typed operation definition (input/output schema, scopes, mode, deadline, idempotency)
       reused by REST, UI and MCP.
- A04: Explicit dependencies without implicit permission inheritance.
- A05: Clear, declared state/data ownership per plugin.
"""

from __future__ import annotations

import enum
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from xgpu.plugins.semver import SemVer, VersionRange
from xgpu.plugins.ui import PluginUi

MANIFEST_SCHEMA_VERSION = "1"
# 2.1.0: optional manifest `ui` (a plugin's declarative dashboard section).
CORE_API_VERSION = "2.1.0"

_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
_NAMESPACE_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_SCOPE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}:[a-z][a-z0-9_.:-]{1,63}$")
_OP_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}\.[a-z][a-z0-9_.-]{1,63}$")


class PluginKind(str, enum.Enum):
    """Two supported extension forms (ADR A02)."""

    INTEGRATION = "integration"  # Out-of-process service (e.g. xgpu-infra, xgpu-harness)
    WORKLOAD = "workload"  # In-process Workload strategy/registry plugin


class OperationMode(str, enum.Enum):
    """Execution model for an operation declared in a plugin manifest."""

    SYNC = "sync"
    ASYNC = "async"


class DataOwner(str, enum.Enum):
    """Canonical state/data owners (ADR A05)."""

    CORE_PG = "core_pg"
    PLUGIN_DB = "plugin_db"
    GIT = "git"
    TERRAFORM_BACKEND = "terraform_backend"
    OBJECT_STORAGE = "object_storage"


class DataOwnershipRule(BaseModel):
    """Declares who owns a logical state domain so plugins never write directly to core tables."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    resource: str = Field(min_length=2, max_length=64)
    owner: DataOwner
    sync_via: Literal["core_api", "events", "internal", "external_backend"] = "core_api"
    notes: str = Field(default="", max_length=256)


class PluginDependency(BaseModel):
    """Required plugin dependency without permission inheritance (ADR A04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_id: str
    version_range: str
    required_capabilities: tuple[str, ...] = ()
    # A04 invariant: depending on another plugin NEVER inherits its permissions.
    inherit_permissions: Literal[False] = False

    @field_validator("plugin_id")
    @classmethod
    def _validate_plugin_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid dependency plugin_id {value!r}")
        return value

    @field_validator("version_range")
    @classmethod
    def _validate_version_range(cls, value: str) -> str:
        VersionRange.parse(value)
        return value.strip()

    @field_validator("required_capabilities")
    @classmethod
    def _validate_capabilities(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for cap in values:
            if not _CAPABILITY_RE.match(cap):
                raise ValueError(f"Invalid required capability name {cap!r}")
        return values

    def parsed_range(self) -> VersionRange:
        return VersionRange.parse(self.version_range)


class CapabilityExport(BaseModel):
    """Named capability exposed by a plugin to core or authorized dependent plugins."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str = "1.0.0"
    description: str = Field(default="", max_length=256)
    required_scopes: tuple[str, ...] = ()

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _CAPABILITY_RE.match(value):
            raise ValueError(f"Invalid capability name {value!r}")
        return value

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        SemVer.parse(value)
        return value.strip()

    @field_validator("required_scopes")
    @classmethod
    def _validate_scopes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for scope in values:
            if not _SCOPE_RE.match(scope):
                raise ValueError(f"Invalid scope format {scope!r} (expected '<namespace>:<action>')")
        return values


class OperationDeclaration(BaseModel):
    """Single operation contract shared across REST, UI and MCP (ADR A03)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str  # Namespaced tool/operation name: <tool_namespace>.<action>
    summary: str = Field(min_length=3, max_length=160)
    description: str = Field(default="", max_length=512)
    mode: OperationMode = OperationMode.ASYNC
    mutating: bool = False
    approval_required: bool = False
    admission_required: bool = False
    idempotent: bool = True
    default_deadline_seconds: int = Field(default=300, ge=1, le=86400)
    required_scopes: tuple[str, ...] = Field(min_length=1)
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})
    output_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not _OP_NAME_RE.match(value):
            raise ValueError(
                f"Invalid operation name {value!r}: must be '<namespace>.<action>' in lowercase ASCII"
            )
        return value

    @field_validator("required_scopes")
    @classmethod
    def _validate_scopes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for scope in values:
            if not _SCOPE_RE.match(scope):
                raise ValueError(f"Invalid scope format {scope!r} (expected '<namespace>:<action>')")
        return values

    @field_validator("input_schema", "output_schema")
    @classmethod
    def _validate_json_schema_object(cls, value: dict[str, Any]) -> dict[str, Any]:
        if value.get("type") != "object":
            raise ValueError("Operation input_schema/output_schema must be a JSON Schema object (type='object')")
        return value


class PluginManifest(BaseModel):
    """Versioned v1 plugin manifest (PLG01)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = MANIFEST_SCHEMA_VERSION
    id: str
    name: str = Field(min_length=2, max_length=80)
    version: str
    kind: PluginKind = PluginKind.INTEGRATION
    repository: str = Field(default="", max_length=128)
    core_api_range: str
    tool_namespace: str
    requires: tuple[PluginDependency, ...] = ()
    capabilities: tuple[CapabilityExport, ...] = ()
    scopes: tuple[str, ...] = ()
    operations: tuple[OperationDeclaration, ...] = ()
    data_ownership: tuple[DataOwnershipRule, ...] = ()
    # Optional dashboard section of the plugin (declarative, see xgpu.plugins.ui).
    ui: PluginUi | None = None

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _SLUG_RE.match(value):
            raise ValueError(f"Invalid plugin id {value!r}: expected lowercase slug matching ^[a-z][a-z0-9-]{{1,47}}$")
        return value

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        SemVer.parse(value)
        return value.strip()

    @field_validator("core_api_range")
    @classmethod
    def _validate_core_api_range(cls, value: str) -> str:
        VersionRange.parse(value)
        return value.strip()

    @field_validator("tool_namespace")
    @classmethod
    def _validate_tool_namespace(cls, value: str) -> str:
        if not _NAMESPACE_RE.match(value):
            raise ValueError(f"Invalid tool_namespace {value!r}")
        return value

    @field_validator("scopes")
    @classmethod
    def _validate_scopes(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        for scope in values:
            if not _SCOPE_RE.match(scope):
                raise ValueError(f"Invalid scope format {scope!r} (expected '<namespace>:<action>')")
        return values

    def parsed_version(self) -> SemVer:
        return SemVer.parse(self.version)

    def parsed_core_range(self) -> VersionRange:
        return VersionRange.parse(self.core_api_range)
