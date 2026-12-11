"""PluginRegistry service: manifest registration, dependency DAG, lifecycle & health checks (PLG02).

Key invariants:
- Reuses PLG01 pure domain validators (``parse_manifest``, ``validate_manifest``).
- Enabling a plugin verifies EVERY required dependency is installed, ENABLED, semver-compatible,
  and exports all required capabilities (ADR A04: dependency never grants permissions).
- Disabling a plugin inspects active dependents; refuses unless ``cascade=True`` or no active dependents.
- Process health failure marks the plugin ``DEGRADED`` / ``UNREACHABLE`` with clear diagnostics and
  NEVER automatically stops running jobs.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.events.outbox import emit
from xgpu.plugins.contract import CORE_API_VERSION, PluginManifest
from xgpu.plugins.models import PluginHealthStatus, PluginInstallation, PluginState
from xgpu.plugins.transport import PluginTransport
from xgpu.plugins.validation import PluginContractError, parse_manifest, validate_manifest

PLUGINS_TOPIC = "plugins"


def _manifest_of(row: PluginInstallation) -> PluginManifest:
    return PluginManifest.model_validate(row.manifest)


def get_installation_or_404(db: Session, plugin_id: str) -> PluginInstallation:
    row = db.query(PluginInstallation).filter(PluginInstallation.plugin_id == plugin_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Plugin {plugin_id!r} is not installed")
    return row


def find_enabled_dependents(db: Session, plugin_id: str) -> list[str]:
    """Return IDs of currently ENABLED plugins that declare ``plugin_id`` in ``requires``."""
    enabled = (
        db.query(PluginInstallation)
        .filter(PluginInstallation.state == PluginState.ENABLED, PluginInstallation.plugin_id != plugin_id)
        .all()
    )
    dependents: list[str] = []
    for row in enabled:
        manifest = _manifest_of(row)
        if any(dep.plugin_id == plugin_id for dep in manifest.requires):
            dependents.append(row.plugin_id)
    return sorted(dependents)


def _check_collisions(db: Session, manifest: PluginManifest, *, exclude_plugin_id: str | None = None) -> None:
    others = db.query(PluginInstallation).all()
    new_ops = {op.name for op in manifest.operations}
    new_caps = {cap.name for cap in manifest.capabilities}
    for other in others:
        if other.plugin_id == exclude_plugin_id:
            continue
        if other.tool_namespace == manifest.tool_namespace:
            raise HTTPException(
                status_code=409,
                detail=f"Tool namespace {manifest.tool_namespace!r} is already owned by plugin {other.plugin_id!r}",
            )
        other_manifest = _manifest_of(other)
        op_conflict = sorted(new_ops & {op.name for op in other_manifest.operations})
        if op_conflict:
            raise HTTPException(
                status_code=409,
                detail=f"Operation name collision with {other.plugin_id!r}: {', '.join(op_conflict)}",
            )
        cap_conflict = sorted(new_caps & {cap.name for cap in other_manifest.capabilities})
        if cap_conflict:
            raise HTTPException(
                status_code=409,
                detail=f"Capability name collision with {other.plugin_id!r}: {', '.join(cap_conflict)}",
            )


def check_dependencies_for_enable(db: Session, manifest: PluginManifest) -> list[dict[str, Any]]:
    """Verify every dependency of ``manifest`` is installed, ENABLED, compatible, and exports capabilities."""
    missing_or_invalid: list[dict[str, Any]] = []
    for dep in manifest.requires:
        target = db.query(PluginInstallation).filter(PluginInstallation.plugin_id == dep.plugin_id).first()
        if target is None:
            missing_or_invalid.append(
                {
                    "plugin_id": dep.plugin_id,
                    "reason": "not_installed",
                    "detail": f"Required plugin {dep.plugin_id!r} is not installed",
                }
            )
            continue
        if target.state != PluginState.ENABLED:
            missing_or_invalid.append(
                {
                    "plugin_id": dep.plugin_id,
                    "reason": "not_enabled",
                    "state": target.state.value,
                    "detail": f"Required plugin {dep.plugin_id!r} is in state {target.state.value} (must be ENABLED)",
                }
            )
            continue
        target_manifest = _manifest_of(target)
        if not dep.parsed_range().matches(target_manifest.parsed_version()):
            missing_or_invalid.append(
                {
                    "plugin_id": dep.plugin_id,
                    "reason": "incompatible_version",
                    "detail": (
                        f"Plugin {manifest.id!r} requires {dep.plugin_id!r} {dep.version_range}, "
                        f"but {target_manifest.version} is installed"
                    ),
                }
            )
            continue
        exported_caps = {cap.name for cap in target_manifest.capabilities}
        missing_caps = sorted(set(dep.required_capabilities) - exported_caps)
        if missing_caps:
            missing_or_invalid.append(
                {
                    "plugin_id": dep.plugin_id,
                    "reason": "missing_capabilities",
                    "detail": f"Plugin {dep.plugin_id!r} does not export required capabilities: {', '.join(missing_caps)}",
                }
            )
    return missing_or_invalid


def register_plugin(
    db: Session,
    manifest_raw: dict[str, Any],
    *,
    base_url: str | None,
    actor: tuple[str, str],
    source: tuple[str, str] | None = None,
    now: datetime | None = None,
) -> PluginInstallation:
    """Validate a PLG01 manifest and register (or upgrade) the plugin in the registry.

    ``source`` is the (repository, ref) the manifest was read from; None for a hand-registered one.
    """
    now = now or datetime.utcnow()
    try:
        manifest = parse_manifest(manifest_raw)
        issues = validate_manifest(manifest, core_api_version=CORE_API_VERSION)
        if issues:
            raise PluginContractError(issues)
    except PluginContractError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    _check_collisions(db, manifest, exclude_plugin_id=manifest.id)

    existing = db.query(PluginInstallation).filter(PluginInstallation.plugin_id == manifest.id).first()
    canonical = manifest.model_dump(mode="json")
    source_repo, source_ref = source or (None, None)
    if existing is None:
        row = PluginInstallation(
            plugin_id=manifest.id,
            name=manifest.name,
            version=manifest.version,
            kind=manifest.kind.value,
            tool_namespace=manifest.tool_namespace,
            base_url=base_url,
            source_repo=source_repo,
            source_ref=source_ref,
            manifest=canonical,
            state=PluginState.INSTALLED,
            health_status=PluginHealthStatus.UNKNOWN,
            catalog_revision=1,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.flush()
        action = "plugin.registered"
        before = None
    else:
        before = {
            "version": existing.version,
            "source_ref": existing.source_ref,
            "state": existing.state.value,
            "base_url": existing.base_url,
        }
        existing.name = manifest.name
        existing.source_repo = source_repo
        existing.source_ref = source_ref
        existing.version = manifest.version
        existing.kind = manifest.kind.value
        existing.tool_namespace = manifest.tool_namespace
        if base_url is not None:
            existing.base_url = base_url
        existing.manifest = canonical
        existing.catalog_revision = (existing.catalog_revision or 0) + 1
        existing.updated_at = now
        row = existing
        action = "plugin.updated"

    emit(db, PLUGINS_TOPIC, action, plugin_id=row.plugin_id, version=row.version, namespace=row.tool_namespace)
    record_audit(
        db,
        actor=actor,
        action=action,
        resource_type="plugin",
        resource_id=row.plugin_id,
        before=before,
        after={
            "version": row.version,
            "source_ref": row.source_ref,
            "state": row.state.value,
            "tool_namespace": row.tool_namespace,
        },
        now=now,
    )
    return row


def enable_plugin(
    db: Session,
    plugin_id: str,
    *,
    actor: tuple[str, str],
    now: datetime | None = None,
) -> PluginInstallation:
    """Enable an installed plugin after verifying all dependencies and capabilities (PLG02)."""
    now = now or datetime.utcnow()
    row = get_installation_or_404(db, plugin_id)
    manifest = _manifest_of(row)
    _check_collisions(db, manifest, exclude_plugin_id=row.plugin_id)

    unmet = check_dependencies_for_enable(db, manifest)
    if unmet:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Cannot enable plugin {plugin_id!r}: unmet dependencies",
                "unmet_dependencies": unmet,
            },
        )

    previous = row.state
    row.state = PluginState.ENABLED
    row.last_error = None
    row.catalog_revision = (row.catalog_revision or 0) + 1
    row.updated_at = now
    emit(db, PLUGINS_TOPIC, "plugin.enabled", plugin_id=row.plugin_id, version=row.version)
    record_audit(
        db,
        actor=actor,
        action="plugin.enabled",
        resource_type="plugin",
        resource_id=row.plugin_id,
        before={"state": previous.value},
        after={"state": row.state.value},
        now=now,
    )
    return row


def disable_plugin(
    db: Session,
    plugin_id: str,
    *,
    actor: tuple[str, str],
    cascade: bool = False,
    now: datetime | None = None,
) -> tuple[PluginInstallation, list[str]]:
    """Disable a plugin; refuses if enabled dependents exist unless ``cascade=True`` (PLG02)."""
    now = now or datetime.utcnow()
    row = get_installation_or_404(db, plugin_id)
    dependents = find_enabled_dependents(db, plugin_id)
    if dependents and not cascade:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"Cannot disable {plugin_id!r}: active dependent plugin(s) require it",
                "dependents": dependents,
            },
        )

    disabled_cascade: list[str] = []
    if dependents and cascade:
        for dep_id in dependents:
            dep_row, nested = disable_plugin(db, dep_id, actor=actor, cascade=True, now=now)
            disabled_cascade.extend(nested)
            disabled_cascade.append(dep_row.plugin_id)

    previous = row.state
    row.state = PluginState.DISABLED
    row.catalog_revision = (row.catalog_revision or 0) + 1
    row.updated_at = now
    emit(db, PLUGINS_TOPIC, "plugin.disabled", plugin_id=row.plugin_id, cascaded=disabled_cascade)
    record_audit(
        db,
        actor=actor,
        action="plugin.disabled",
        resource_type="plugin",
        resource_id=row.plugin_id,
        before={"state": previous.value},
        after={"state": row.state.value, "cascaded_dependents": disabled_cascade},
        now=now,
    )
    return row, disabled_cascade


def check_plugin_health(
    db: Session,
    plugin_id: str,
    transport: PluginTransport,
    *,
    now: datetime | None = None,
) -> PluginInstallation:
    """Probe plugin health without disturbing running jobs; marks DEGRADED on process failure (PLG02)."""
    now = now or datetime.utcnow()
    row = get_installation_or_404(db, plugin_id)
    if row.state == PluginState.DISABLED:
        return row
    if not row.base_url:
        row.health_status = PluginHealthStatus.HEALTHY
        row.last_health_check_at = now
        row.last_error = None
        return row

    res = transport.health_check(row.base_url)
    row.last_health_check_at = now
    if res.healthy:
        row.health_status = PluginHealthStatus.HEALTHY
        row.last_error = None
        if row.state == PluginState.DEGRADED:
            row.state = PluginState.ENABLED
    else:
        row.health_status = PluginHealthStatus.UNREACHABLE if res.status_code is None else PluginHealthStatus.DEGRADED
        row.last_error = res.detail or f"Health probe failed (HTTP {res.status_code})"
        if row.state == PluginState.ENABLED:
            row.state = PluginState.DEGRADED
            emit(
                db,
                PLUGINS_TOPIC,
                "plugin.degraded",
                plugin_id=row.plugin_id,
                health_status=row.health_status.value,
                error=row.last_error,
            )
    row.updated_at = now
    return row


def plugin_catalog_version(db: Session) -> int:
    """Monotonic revision sum across all registered plugins (used by MCP tools/list change detection)."""
    rows = db.query(PluginInstallation.catalog_revision).all()
    return sum(int(r[0] or 0) for r in rows)
