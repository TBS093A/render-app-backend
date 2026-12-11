"""Pure domain validation and dependency graph resolution for plugin manifests (PLG01).

All checks are deterministic and free of I/O so they can run in CI, unit tests, plugin SDKs,
and the upcoming PluginRegistry (PLG02).
"""

from __future__ import annotations

import enum
import json
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from pydantic import ValidationError

from xgpu.plugins.contract import CORE_API_VERSION, MANIFEST_SCHEMA_VERSION, PluginManifest
from xgpu.plugins.semver import SemVer


class IssueCode(str, enum.Enum):
    SCHEMA_VALIDATION = "SCHEMA_VALIDATION"
    UNSUPPORTED_SCHEMA_VERSION = "UNSUPPORTED_SCHEMA_VERSION"
    INCOMPATIBLE_CORE_API = "INCOMPATIBLE_CORE_API"
    DUPLICATE_PLUGIN_ID = "DUPLICATE_PLUGIN_ID"
    DUPLICATE_OPERATION = "DUPLICATE_OPERATION"
    DUPLICATE_CAPABILITY = "DUPLICATE_CAPABILITY"
    DUPLICATE_SCOPE = "DUPLICATE_SCOPE"
    DUPLICATE_DEPENDENCY = "DUPLICATE_DEPENDENCY"
    NAMESPACE_MISMATCH = "NAMESPACE_MISMATCH"
    UNDECLARED_SCOPE = "UNDECLARED_SCOPE"
    SELF_DEPENDENCY = "SELF_DEPENDENCY"
    MISSING_DEPENDENCY = "MISSING_DEPENDENCY"
    INCOMPATIBLE_DEPENDENCY = "INCOMPATIBLE_DEPENDENCY"
    MISSING_CAPABILITY = "MISSING_CAPABILITY"
    DEPENDENCY_CYCLE = "DEPENDENCY_CYCLE"
    UNDECLARED_UI_OPERATION = "UNDECLARED_UI_OPERATION"


@dataclass(frozen=True)
class ValidationIssue:
    """Single actionable contract violation."""

    code: IssueCode
    message: str
    plugin_id: str | None = None
    field: str | None = None


class PluginContractError(ValueError):
    """Raised when one or more plugin manifests violate the contract v1 rules."""

    def __init__(self, issues: list[ValidationIssue]):
        self.issues = tuple(issues)
        summary = "; ".join(f"[{issue.code.value}] {issue.message}" for issue in issues)
        super().__init__(summary)

    @property
    def codes(self) -> frozenset[IssueCode]:
        return frozenset(issue.code for issue in self.issues)


def load_manifest_file(path: Path | str) -> PluginManifest:
    """Load and parse a JSON manifest file into a :class:`PluginManifest`."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_manifest(raw)


def parse_manifest(raw: dict) -> PluginManifest:
    """Parse a raw dictionary into a :class:`PluginManifest`, wrapping Pydantic errors."""
    try:
        return PluginManifest.model_validate(raw)
    except ValidationError as exc:
        issues = [
            ValidationIssue(
                code=IssueCode.SCHEMA_VALIDATION,
                message=f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}",
                plugin_id=raw.get("id") if isinstance(raw, dict) else None,
                field=".".join(str(p) for p in err["loc"]) or None,
            )
            for err in exc.errors()
        ]
        raise PluginContractError(issues) from exc


def validate_manifest(
    manifest: PluginManifest,
    core_api_version: str = CORE_API_VERSION,
) -> list[ValidationIssue]:
    """Validate a single manifest against the v1 contract and target core API version."""
    issues: list[ValidationIssue] = []
    core_ver = SemVer.parse(core_api_version)

    if manifest.schema_version != MANIFEST_SCHEMA_VERSION:
        issues.append(
            ValidationIssue(
                code=IssueCode.UNSUPPORTED_SCHEMA_VERSION,
                plugin_id=manifest.id,
                field="schema_version",
                message=(
                    f"Plugin {manifest.id!r} uses schema_version {manifest.schema_version!r}; "
                    f"expected {MANIFEST_SCHEMA_VERSION!r}"
                ),
            )
        )

    if not manifest.parsed_core_range().matches(core_ver):
        issues.append(
            ValidationIssue(
                code=IssueCode.INCOMPATIBLE_CORE_API,
                plugin_id=manifest.id,
                field="core_api_range",
                message=(
                    f"Plugin {manifest.id!r} requires core API {manifest.core_api_range}, "
                    f"which is incompatible with current core {core_ver}"
                ),
            )
        )

    seen_scopes: set[str] = set()
    for scope in manifest.scopes:
        if scope in seen_scopes:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_SCOPE,
                    plugin_id=manifest.id,
                    field="scopes",
                    message=f"Duplicate scope {scope!r} in plugin {manifest.id!r}",
                )
            )
        seen_scopes.add(scope)

    seen_caps: set[str] = set()
    for cap in manifest.capabilities:
        if cap.name in seen_caps:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_CAPABILITY,
                    plugin_id=manifest.id,
                    field="capabilities",
                    message=f"Duplicate capability {cap.name!r} in plugin {manifest.id!r}",
                )
            )
        seen_caps.add(cap.name)
        for scope in cap.required_scopes:
            if scope not in seen_scopes:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.UNDECLARED_SCOPE,
                        plugin_id=manifest.id,
                        field="capabilities",
                        message=f"Capability {cap.name!r} references undeclared scope {scope!r}",
                    )
                )

    expected_prefix = f"{manifest.tool_namespace}."
    seen_ops: set[str] = set()
    for op in manifest.operations:
        if not op.name.startswith(expected_prefix):
            issues.append(
                ValidationIssue(
                    code=IssueCode.NAMESPACE_MISMATCH,
                    plugin_id=manifest.id,
                    field="operations",
                    message=(
                        f"Operation {op.name!r} in plugin {manifest.id!r} must start with "
                        f"namespace prefix {expected_prefix!r}"
                    ),
                )
            )
        if op.name in seen_ops:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_OPERATION,
                    plugin_id=manifest.id,
                    field="operations",
                    message=f"Duplicate operation {op.name!r} in plugin {manifest.id!r}",
                )
            )
        seen_ops.add(op.name)
        for scope in op.required_scopes:
            if scope not in seen_scopes:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.UNDECLARED_SCOPE,
                        plugin_id=manifest.id,
                        field="operations",
                        message=f"Operation {op.name!r} references undeclared scope {scope!r}",
                    )
                )

    seen_deps: set[str] = set()
    for dep in manifest.requires:
        if dep.plugin_id == manifest.id:
            issues.append(
                ValidationIssue(
                    code=IssueCode.SELF_DEPENDENCY,
                    plugin_id=manifest.id,
                    field="requires",
                    message=f"Plugin {manifest.id!r} cannot depend on itself",
                )
            )
        if dep.plugin_id in seen_deps:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_DEPENDENCY,
                    plugin_id=manifest.id,
                    field="requires",
                    message=f"Duplicate dependency on {dep.plugin_id!r} in plugin {manifest.id!r}",
                )
            )
        seen_deps.add(dep.plugin_id)

    # A dashboard page may only run the plugin's own declared operations.
    if manifest.ui is not None:
        for ref in sorted(manifest.ui.operation_refs() - seen_ops):
            issues.append(
                ValidationIssue(
                    code=IssueCode.UNDECLARED_UI_OPERATION,
                    plugin_id=manifest.id,
                    field="ui",
                    message=f"ui of plugin {manifest.id!r} references operation {ref!r}, which it does not declare",
                )
            )

    return issues


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    """Return the first directed cycle path ``[a, b, ..., a]`` in ``graph``, or None if acyclic."""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {node: WHITE for node in graph}
    stack: list[str] = []

    def dfs(node: str) -> list[str] | None:
        color[node] = GRAY
        stack.append(node)
        for nxt in graph.get(node, ()):
            state = color.get(nxt, WHITE)
            if state == GRAY:
                idx = stack.index(nxt)
                return stack[idx:] + [nxt]
            if state == WHITE and nxt in graph:
                cycle = dfs(nxt)
                if cycle:
                    return cycle
        stack.pop()
        color[node] = BLACK
        return None

    for node in sorted(graph):
        if color[node] == WHITE:
            cycle = dfs(node)
            if cycle:
                return cycle
    return None


def validate_manifest_set(
    manifests: Iterable[PluginManifest],
    core_api_version: str = CORE_API_VERSION,
) -> list[str]:
    """Validate a set of plugin manifests together and return topological install order.

    Raises :class:`PluginContractError` containing all detected contract violations.
    """
    manifest_list = list(manifests)
    issues: list[ValidationIssue] = []

    by_id: dict[str, PluginManifest] = {}
    op_owners: dict[str, str] = {}
    cap_owners: dict[str, str] = {}

    for manifest in manifest_list:
        issues.extend(validate_manifest(manifest, core_api_version=core_api_version))
        if manifest.id in by_id:
            issues.append(
                ValidationIssue(
                    code=IssueCode.DUPLICATE_PLUGIN_ID,
                    plugin_id=manifest.id,
                    field="id",
                    message=f"Duplicate plugin id {manifest.id!r}",
                )
            )
        else:
            by_id[manifest.id] = manifest

        for op in manifest.operations:
            previous = op_owners.get(op.name)
            if previous is not None and previous != manifest.id:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.DUPLICATE_OPERATION,
                        plugin_id=manifest.id,
                        field="operations",
                        message=(
                            f"Duplicate tool/operation name {op.name!r}: "
                            f"already declared by plugin {previous!r}"
                        ),
                    )
                )
            else:
                op_owners[op.name] = manifest.id

        for cap in manifest.capabilities:
            previous_cap = cap_owners.get(cap.name)
            if previous_cap is not None and previous_cap != manifest.id:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.DUPLICATE_CAPABILITY,
                        plugin_id=manifest.id,
                        field="capabilities",
                        message=(
                            f"Duplicate capability {cap.name!r}: "
                            f"already exported by plugin {previous_cap!r}"
                        ),
                    )
                )
            else:
                cap_owners[cap.name] = manifest.id

    # Cross-plugin dependency and capability checks
    dep_graph: dict[str, list[str]] = {pid: [] for pid in by_id}
    for manifest in by_id.values():
        for dep in manifest.requires:
            if dep.plugin_id == manifest.id:
                continue
            target = by_id.get(dep.plugin_id)
            if target is None:
                issues.append(
                    ValidationIssue(
                        code=IssueCode.MISSING_DEPENDENCY,
                        plugin_id=manifest.id,
                        field="requires",
                        message=f"Plugin {manifest.id!r} requires missing plugin {dep.plugin_id!r}",
                    )
                )
                continue
            dep_graph[manifest.id].append(dep.plugin_id)
            if not dep.parsed_range().matches(target.parsed_version()):
                issues.append(
                    ValidationIssue(
                        code=IssueCode.INCOMPATIBLE_DEPENDENCY,
                        plugin_id=manifest.id,
                        field="requires",
                        message=(
                            f"Plugin {manifest.id!r} requires {dep.plugin_id!r} {dep.version_range}, "
                            f"but version {target.version} is provided"
                        ),
                    )
                )
            exported_caps = {cap.name for cap in target.capabilities}
            for req_cap in dep.required_capabilities:
                if req_cap not in exported_caps:
                    issues.append(
                        ValidationIssue(
                            code=IssueCode.MISSING_CAPABILITY,
                            plugin_id=manifest.id,
                            field="requires",
                            message=(
                                f"Plugin {manifest.id!r} requires capability {req_cap!r} from "
                                f"{dep.plugin_id!r}, which does not export it"
                            ),
                        )
                    )

    cycle = _find_cycle(dep_graph)
    if cycle is not None:
        issues.append(
            ValidationIssue(
                code=IssueCode.DEPENDENCY_CYCLE,
                plugin_id=cycle[0],
                field="requires",
                message=f"Plugin dependency cycle detected: {' -> '.join(cycle)}",
            )
        )

    if issues:
        raise PluginContractError(issues)

    # Topological sort (dependencies first) via Kahn's algorithm, deterministic alphabetical tie-breaking.
    in_degree: dict[str, int] = {pid: len(deps) for pid, deps in dep_graph.items()}
    dependents: dict[str, list[str]] = {pid: [] for pid in by_id}
    for pid, deps in dep_graph.items():
        for dep_id in deps:
            dependents[dep_id].append(pid)

    ready = deque(sorted(pid for pid, deg in in_degree.items() if deg == 0))
    order: list[str] = []
    while ready:
        node = ready.popleft()
        order.append(node)
        for dependent in sorted(dependents[node]):
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                ready.append(dependent)
    return order
