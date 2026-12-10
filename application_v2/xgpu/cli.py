"""Declarative Job Spec Parser, Thin Control-Plane SDK & CLI (Stage T1: X01).

Design invariants (per X01):
- Strictly separated from the M03 telemetry SDK (``xgpu.experiments.sdk``): this module is the
  control-plane client & declarative CLI (``submit``, ``status``, ``logs``, ``cancel``, ``clone``,
  ``export-manifest``).
- Declarative YAML/JSON job definitions carry an explicit ``schema_version`` (e.g. ``xgpu/v1``);
  unsupported versions fail with a clear ``SchemaCompatibilityError``.
- Re-submitting the exact same spec with the same ``idempotency_key`` deduplicates cleanly instead
  of launching duplicate GPU runs.
- Zero extra third-party runtime dependencies: supports JSON and standard YAML subset cleanly.
"""

from __future__ import annotations

import hashlib
import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol

SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"xgpu/v1"})


class SchemaCompatibilityError(ValueError):
    """Raised when a declarative job file uses an unsupported schema_version (X01)."""


@dataclass(frozen=True)
class DeclarativeJobSpec:
    schema_version: str
    workload_type: str
    params: dict[str, Any]
    project_id: int | None = None
    priority: int = 0
    placement: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str | None = None
    name: str | None = None

    def deterministic_idempotency_key(self) -> str:
        if self.idempotency_key:
            return self.idempotency_key
        canonical = json.dumps(
            {
                "schema_version": self.schema_version,
                "workload_type": self.workload_type,
                "params": self.params,
                "project_id": self.project_id,
                "placement": self.placement,
                "name": self.name,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return "spec-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    def to_submit_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "workload_type": self.workload_type,
            "params": dict(self.params),
            "priority": self.priority,
            "placement": dict(self.placement),
        }
        if self.project_id is not None:
            payload["project_id"] = self.project_id
        return payload


def _parse_yaml_or_json(raw: str) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError("Empty job specification")
    if text.startswith("{"):
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Job spec root must be a mapping")
        return parsed
    try:
        import yaml  # type: ignore[import-untyped]

        parsed = yaml.safe_load(text)
        if not isinstance(parsed, dict):
            raise ValueError("Job spec root must be a YAML mapping")
        return parsed
    except ModuleNotFoundError:
        # Lightweight stdlib fallback for simple indented key: value YAML documents
        return _parse_simple_yaml(text)


def _coerce_scalar(val: str) -> Any:
    v = val.strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    if v.lower() == "true":
        return True
    if v.lower() == "false":
        return False
    if v.lower() in ("null", "~"):
        return None
    try:
        return int(v)
    except ValueError:
        pass
    try:
        return float(v)
    except ValueError:
        return v


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        key, sep, rest = line.lstrip(" ").partition(":")
        if not sep:
            raise ValueError(f"Invalid YAML line: {raw_line!r}")
        key = key.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if rest.strip() == "":
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _coerce_scalar(rest)
    return root


def load_job_spec(raw_text: str) -> DeclarativeJobSpec:
    """Parse and validate a versioned YAML/JSON declarative XGPU job spec (X01)."""
    data = _parse_yaml_or_json(raw_text)
    version = str(data.get("schema_version") or "").strip()
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise SchemaCompatibilityError(
            f"Unsupported schema_version {version!r}; supported versions: {sorted(SUPPORTED_SCHEMA_VERSIONS)}"
        )
    workload_type = str(data.get("workload_type") or "").strip()
    if not workload_type:
        raise ValueError("Job spec requires non-empty 'workload_type'")
    params = data.get("params")
    if not isinstance(params, dict):
        raise ValueError("Job spec requires a 'params' mapping")
    placement = data.get("placement") or {}
    if not isinstance(placement, dict):
        raise ValueError("Job spec 'placement' must be a mapping")
    return DeclarativeJobSpec(
        schema_version=version,
        workload_type=workload_type,
        params=params,
        project_id=int(data["project_id"]) if data.get("project_id") is not None else None,
        priority=int(data.get("priority", 0)),
        placement=placement,
        idempotency_key=str(data["idempotency_key"]) if data.get("idempotency_key") else None,
        name=str(data["name"]) if data.get("name") else None,
    )


class ControlPlaneTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...


class UrllibControlPlaneTransport:
    """Stdlib HTTP transport for the XGPU Control-Plane SDK & CLI (X01)."""

    def __init__(self, base_url: str, token: str, timeout_seconds: float = 15.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_seconds = timeout_seconds

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        req_headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:  # noqa: S310
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}


class XgpuControlPlaneClient:
    """Thin Control-Plane SDK implementing submit/status/logs/cancel/clone/export-manifest (X01)."""

    def __init__(self, transport: ControlPlaneTransport) -> None:
        self.transport = transport

    def submit_spec(self, spec: DeclarativeJobSpec, *, idempotency_key: str | None = None) -> dict[str, Any]:
        idem = idempotency_key or spec.deterministic_idempotency_key()
        return self.transport.request(
            "POST",
            "/jobs",
            body=spec.to_submit_payload(),
            headers={"Idempotency-Key": idem},
        )

    def status(self, job_id: str) -> dict[str, Any]:
        return self.transport.request("GET", f"/jobs/{job_id}")

    def logs(self, job_id: str) -> dict[str, Any]:
        return self.transport.request("GET", f"/jobs/{job_id}/logs")

    def cancel(self, job_id: str) -> dict[str, Any]:
        return self.transport.request("POST", f"/jobs/{job_id}/cancel")

    def clone_run(self, run_id: str, *, override_params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.transport.request(
            "POST",
            f"/experiments/v1/runs/{run_id}/clone",
            body={"override_params": override_params or {}},
        )

    def export_manifest(self, run_id: str) -> dict[str, Any]:
        return self.transport.request("GET", f"/experiments/v1/runs/{run_id}/manifest")


def run_cli(argv: list[str], client: XgpuControlPlaneClient) -> dict[str, Any]:
    """Dispatch xgpu CLI subcommands (submit, status, logs, cancel, clone, export-manifest) (X01)."""
    if not argv:
        raise ValueError("Usage: xgpu <submit|status|logs|cancel|clone|export-manifest> ...")
    cmd = argv[0]
    if cmd == "submit":
        if len(argv) < 2:
            raise ValueError("submit requires a spec text or --spec payload")
        raw = argv[1]
        spec = load_job_spec(raw)
        idem = argv[2] if len(argv) > 2 else None
        return client.submit_spec(spec, idempotency_key=idem)
    if cmd == "status":
        return client.status(argv[1])
    if cmd == "logs":
        return client.logs(argv[1])
    if cmd == "cancel":
        return client.cancel(argv[1])
    if cmd == "clone":
        return client.clone_run(argv[1])
    if cmd == "export-manifest":
        return client.export_manifest(argv[1])
    raise ValueError(f"Unknown xgpu command: {cmd!r}")
