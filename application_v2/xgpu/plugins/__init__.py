"""XGPU plugin contract v1 (PLG01).

Public facade exporting manifest schemas, semantic version range value objects, validation
functions, and the Terraform-free reference test plugin.
"""

from xgpu.plugins.contract import (
    CORE_API_VERSION,
    MANIFEST_SCHEMA_VERSION,
    CapabilityExport,
    DataOwner,
    DataOwnershipRule,
    OperationDeclaration,
    OperationMode,
    PluginDependency,
    PluginKind,
    PluginManifest,
)
from xgpu.plugins.semver import SemVer, VersionClause, VersionRange
from xgpu.plugins.testing import (
    InMemoryTestPlugin,
    OperationInvocation,
    OperationResult,
    PluginAuthorizationError,
    PluginOperationPort,
    UnknownOperationError,
    build_echo_test_manifest,
)
from xgpu.plugins.validation import (
    IssueCode,
    PluginContractError,
    ValidationIssue,
    load_manifest_file,
    parse_manifest,
    validate_manifest,
    validate_manifest_set,
)

__all__ = [
    "CORE_API_VERSION",
    "MANIFEST_SCHEMA_VERSION",
    "CapabilityExport",
    "DataOwner",
    "DataOwnershipRule",
    "InMemoryTestPlugin",
    "IssueCode",
    "OperationDeclaration",
    "OperationInvocation",
    "OperationMode",
    "OperationResult",
    "PluginAuthorizationError",
    "PluginContractError",
    "PluginDependency",
    "PluginKind",
    "PluginManifest",
    "PluginOperationPort",
    "SemVer",
    "UnknownOperationError",
    "ValidationIssue",
    "VersionClause",
    "VersionRange",
    "build_echo_test_manifest",
    "load_manifest_file",
    "parse_manifest",
    "validate_manifest",
    "validate_manifest_set",
]
