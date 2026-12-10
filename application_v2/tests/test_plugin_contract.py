"""Tests for Plugin Contract v1 (PLG01): SemVer, manifest validation, graph resolution, test plugin."""

from __future__ import annotations

from pathlib import Path

import pytest

from xgpu.plugins import (
    CORE_API_VERSION,
    InMemoryTestPlugin,
    IssueCode,
    OperationInvocation,
    PluginAuthorizationError,
    PluginContractError,
    SemVer,
    UnknownOperationError,
    VersionRange,
    load_manifest_file,
    parse_manifest,
    validate_manifest,
    validate_manifest_set,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_DIR = REPO_ROOT / "docs" / "plugins" / "examples"


def _minimal_manifest(**overrides) -> dict:
    base = {
        "schema_version": "1",
        "id": "xgpu-sample",
        "name": "Sample Plugin",
        "version": "1.0.0",
        "kind": "integration",
        "core_api_range": ">=2.0.0,<3.0.0",
        "tool_namespace": "sample",
        "scopes": ["sample:read"],
        "capabilities": [
            {"name": "sample.read", "version": "1.0.0", "required_scopes": ["sample:read"]}
        ],
        "operations": [
            {
                "name": "sample.get",
                "summary": "Read sample state",
                "mode": "sync",
                "required_scopes": ["sample:read"],
            }
        ],
    }
    base.update(overrides)
    return base


# --- SemVer & VersionRange -----------------------------------------------------------------------


def test_semver_ordering_and_ranges():
    assert SemVer.parse("2.0.0-alpha.1") < SemVer.parse("2.0.0-alpha.2")
    assert SemVer.parse("2.0.0-rc.1") < SemVer.parse("2.0.0")
    assert SemVer.parse("2.0.0+build.1") == SemVer.parse("2.0.0+build.2")

    caret = VersionRange.parse("^2.1.0")
    assert caret.matches("2.1.0")
    assert caret.matches("2.9.4")
    assert not caret.matches("2.0.9")
    assert not caret.matches("3.0.0")

    caret_zero = VersionRange.parse("^0.2.3")
    assert caret_zero.matches("0.2.9")
    assert not caret_zero.matches("0.3.0")

    tilde = VersionRange.parse("~2.1.0")
    assert tilde.matches("2.1.5")
    assert not tilde.matches("2.2.0")

    compound = VersionRange.parse(">=2.0.0,<3.0.0,!=2.1.0")
    assert compound.matches("2.0.0")
    assert not compound.matches("2.1.0")
    assert not compound.matches("3.0.0")

    with pytest.raises(ValueError):
        SemVer.parse("2.0")
    with pytest.raises(ValueError):
        VersionRange.parse("")


# --- Example manifests (infra, harness, test-echo) -----------------------------------------------


def test_example_manifests_pass_validation_and_sort_dependencies_first():
    infra = load_manifest_file(EXAMPLES_DIR / "xgpu-infra.manifest.json")
    harness = load_manifest_file(EXAMPLES_DIR / "xgpu-harness.manifest.json")
    echo = load_manifest_file(EXAMPLES_DIR / "xgpu-test-echo.manifest.json")

    for manifest in (infra, harness, echo):
        assert validate_manifest(manifest, core_api_version=CORE_API_VERSION) == []

    # Regardless of input order, xgpu-infra must precede xgpu-harness.
    order = validate_manifest_set([harness, echo, infra], core_api_version=CORE_API_VERSION)
    assert order.index("xgpu-infra") < order.index("xgpu-harness")
    assert set(order) == {"xgpu-infra", "xgpu-harness", "xgpu-test-echo"}


# --- Rejection criteria from PLG01 ---------------------------------------------------------------


def test_incompatible_core_version_is_rejected():
    manifest = parse_manifest(_minimal_manifest(core_api_range=">=3.0.0,<4.0.0"))
    issues = validate_manifest(manifest, core_api_version="2.0.0")
    assert any(i.code == IssueCode.INCOMPATIBLE_CORE_API for i in issues)

    with pytest.raises(PluginContractError) as exc_info:
        validate_manifest_set([manifest], core_api_version="2.0.0")
    assert IssueCode.INCOMPATIBLE_CORE_API in exc_info.value.codes


def test_duplicate_operation_within_manifest_and_across_plugins_is_rejected():
    dup_internal = parse_manifest(
        _minimal_manifest(
            operations=[
                {"name": "sample.get", "summary": "Read A", "required_scopes": ["sample:read"]},
                {"name": "sample.get", "summary": "Read B", "required_scopes": ["sample:read"]},
            ]
        )
    )
    assert any(i.code == IssueCode.DUPLICATE_OPERATION for i in validate_manifest(dup_internal))

    first = parse_manifest(_minimal_manifest(id="plugin-a", tool_namespace="shared"))
    second = parse_manifest(
        _minimal_manifest(
            id="plugin-b",
            tool_namespace="shared",
            capabilities=[{"name": "sample.other", "version": "1.0.0", "required_scopes": ["sample:read"]}],
            operations=[{"name": "shared.ping", "summary": "Ping", "required_scopes": ["sample:read"]}],
        )
    )
    first_fixed = parse_manifest(
        _minimal_manifest(
            id="plugin-a",
            tool_namespace="shared",
            operations=[{"name": "shared.ping", "summary": "Ping A", "required_scopes": ["sample:read"]}],
        )
    )
    with pytest.raises(PluginContractError) as exc_info:
        validate_manifest_set([first_fixed, second])
    assert IssueCode.DUPLICATE_OPERATION in exc_info.value.codes
    # Also ensure first (with wrong namespace 'sample.get' under 'shared') is caught.
    assert any(i.code == IssueCode.NAMESPACE_MISMATCH for i in validate_manifest(first))


def test_dependency_cycles_are_rejected():
    plugin_a = parse_manifest(
        _minimal_manifest(
            id="plugin-a",
            tool_namespace="alpha",
            scopes=["alpha:read"],
            capabilities=[{"name": "alpha.cap", "version": "1.0.0", "required_scopes": ["alpha:read"]}],
            operations=[{"name": "alpha.run", "summary": "Run alpha", "required_scopes": ["alpha:read"]}],
            requires=[{"plugin_id": "plugin-b", "version_range": "^1.0.0"}],
        )
    )
    plugin_b = parse_manifest(
        _minimal_manifest(
            id="plugin-b",
            tool_namespace="beta",
            scopes=["beta:read"],
            capabilities=[{"name": "beta.cap", "version": "1.0.0", "required_scopes": ["beta:read"]}],
            operations=[{"name": "beta.run", "summary": "Run beta", "required_scopes": ["beta:read"]}],
            requires=[{"plugin_id": "plugin-c", "version_range": "^1.0.0"}],
        )
    )
    plugin_c = parse_manifest(
        _minimal_manifest(
            id="plugin-c",
            tool_namespace="gamma",
            scopes=["gamma:read"],
            capabilities=[{"name": "gamma.cap", "version": "1.0.0", "required_scopes": ["gamma:read"]}],
            operations=[{"name": "gamma.run", "summary": "Run gamma", "required_scopes": ["gamma:read"]}],
            requires=[{"plugin_id": "plugin-a", "version_range": "^1.0.0"}],
        )
    )

    with pytest.raises(PluginContractError) as exc_info:
        validate_manifest_set([plugin_a, plugin_b, plugin_c])
    assert IssueCode.DEPENDENCY_CYCLE in exc_info.value.codes


def test_self_dependency_missing_dep_and_missing_capability_are_rejected():
    self_dep = parse_manifest(
        _minimal_manifest(requires=[{"plugin_id": "xgpu-sample", "version_range": "^1.0.0"}])
    )
    assert any(i.code == IssueCode.SELF_DEPENDENCY for i in validate_manifest(self_dep))

    harness = load_manifest_file(EXAMPLES_DIR / "xgpu-harness.manifest.json")
    with pytest.raises(PluginContractError) as missing_exc:
        validate_manifest_set([harness])
    assert IssueCode.MISSING_DEPENDENCY in missing_exc.value.codes

    # Provide xgpu-infra with wrong version and missing capability
    bad_infra = parse_manifest(
        _minimal_manifest(
            id="xgpu-infra",
            version="2.0.0",
            tool_namespace="infra",
            scopes=["infra:read"],
            capabilities=[{"name": "infra.inventory.read", "version": "1.0.0", "required_scopes": ["infra:read"]}],
            operations=[{"name": "infra.list", "summary": "List infra", "required_scopes": ["infra:read"]}],
        )
    )
    with pytest.raises(PluginContractError) as mismatch_exc:
        validate_manifest_set([bad_infra, harness])
    assert IssueCode.INCOMPATIBLE_DEPENDENCY in mismatch_exc.value.codes
    assert IssueCode.MISSING_CAPABILITY in mismatch_exc.value.codes


def test_permission_inheritance_cannot_be_enabled_in_manifest():
    raw = _minimal_manifest(
        requires=[
            {
                "plugin_id": "xgpu-infra",
                "version_range": "^0.1.0",
                "inherit_permissions": True,
            }
        ]
    )
    with pytest.raises(PluginContractError) as exc_info:
        parse_manifest(raw)
    assert IssueCode.SCHEMA_VALIDATION in exc_info.value.codes


def test_undeclared_operation_scope_and_unsupported_schema_version_are_rejected():
    bad = parse_manifest(
        _minimal_manifest(
            schema_version="2",
            operations=[
                {"name": "sample.get", "summary": "Read sample", "required_scopes": ["sample:admin"]}
            ],
        )
    )
    codes = {i.code for i in validate_manifest(bad)}
    assert IssueCode.UNSUPPORTED_SCHEMA_VERSION in codes
    assert IssueCode.UNDECLARED_SCOPE in codes


# --- Terraform-free reference test plugin --------------------------------------------------------


def test_in_memory_echo_plugin_exercises_contract_without_terraform():
    plugin = InMemoryTestPlugin()
    file_manifest = load_manifest_file(EXAMPLES_DIR / "xgpu-test-echo.manifest.json")
    assert plugin.manifest == file_manifest

    # Sync read operation
    pong = plugin.invoke(
        OperationInvocation(
            operation="echo.ping",
            payload={"message": "hello-xgpu"},
            actor_id="user-1",
            project_id="proj-a",
            granted_scopes=frozenset({"echo:read"}),
        )
    )
    assert pong.status == "SUCCEEDED"
    assert pong.output == {"message": "hello-xgpu", "actor_id": "user-1", "project_id": "proj-a"}

    # Missing scope is denied
    with pytest.raises(PluginAuthorizationError):
        plugin.invoke(
            OperationInvocation(
                operation="echo.simulate_job",
                payload={"target": "lab-host-1"},
                actor_id="user-1",
                project_id="proj-a",
                granted_scopes=frozenset({"echo:read"}),
            )
        )

    # Async mutating operation with idempotency key deduplicates replay
    first = plugin.invoke(
        OperationInvocation(
            operation="echo.simulate_job",
            payload={"target": "lab-host-1"},
            actor_id="user-1",
            project_id="proj-a",
            granted_scopes=frozenset({"echo:run"}),
            idempotency_key="req-42",
        )
    )
    replay = plugin.invoke(
        OperationInvocation(
            operation="echo.simulate_job",
            payload={"target": "lab-host-1"},
            actor_id="user-1",
            project_id="proj-a",
            granted_scopes=frozenset({"echo:run"}),
            idempotency_key="req-42",
        )
    )
    assert first.status == "ACCEPTED"
    assert first.replayed is False
    assert replay.replayed is True
    assert replay.operation_id == first.operation_id

    # Unknown operation is rejected
    with pytest.raises(UnknownOperationError):
        plugin.invoke(
            OperationInvocation(
                operation="echo.unknown",
                payload={},
                actor_id="user-1",
                project_id="proj-a",
                granted_scopes=frozenset({"echo:read"}),
            )
        )
