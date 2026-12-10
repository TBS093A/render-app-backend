"""PluginTransport port and HTTP/Fake adapters for out-of-process plugins (PLG02, PLG03, PLG04)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Protocol


def _validate_http_url(url: str) -> str:
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError(f"Plugin URL must use http:// or https:// scheme: {url!r}")
    return url


@dataclass(frozen=True)
class PluginHealthResult:
    healthy: bool
    status_code: int | None = None
    detail: str | None = None
    version: str | None = None


@dataclass(frozen=True)
class PluginExecutionResult:
    status: str  # "RUNNING" | "SUCCEEDED" | "FAILED"
    output: dict[str, Any] | None = None
    error: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    progress: float = 0.0
    logs_url: str | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)


class PluginTransport(Protocol):
    """Port used by Core to call out-of-process integration plugins over versioned HTTP."""

    def health_check(self, base_url: str, *, timeout_seconds: float = 3.0) -> PluginHealthResult: ...

    def execute_operation(
        self,
        base_url: str,
        *,
        operation_id: str,
        operation_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> PluginExecutionResult: ...

    def invoke_capability(
        self,
        base_url: str,
        *,
        capability_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]: ...


class HttpPluginTransport:
    """Production zero-dependency HTTP adapter for out-of-process plugins (ADR A01)."""

    def health_check(self, base_url: str, *, timeout_seconds: float = 3.0) -> PluginHealthResult:
        url = _validate_http_url(base_url.rstrip("/") + "/health")
        req = urllib.request.Request(url, method="GET")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
                raw = resp.read()
                body = json.loads(raw.decode("utf-8")) if raw else {}
                return PluginHealthResult(
                    healthy=True,
                    status_code=resp.status,
                    detail=body.get("status", "ok"),
                    version=body.get("version"),
                )
        except urllib.error.HTTPError as exc:
            return PluginHealthResult(healthy=False, status_code=exc.code, detail=exc.read().decode("utf-8", "replace")[:300])
        except Exception as exc:
            return PluginHealthResult(healthy=False, status_code=None, detail=f"{type(exc).__name__}: {exc}")

    def execute_operation(
        self,
        base_url: str,
        *,
        operation_id: str,
        operation_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> PluginExecutionResult:
        url = _validate_http_url(base_url.rstrip("/") + "/operations/execute")
        headers = {
            "Authorization": f"Bearer {delegation_token}",
            "X-Request-Id": correlation_id,
            "Content-Type": "application/json",
        }
        body = json.dumps(
            {
                "operation_id": operation_id,
                "operation_name": operation_name,
                "input": payload,
            }
        ).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8"))
                return PluginExecutionResult(
                    status=str(data.get("status", "RUNNING")),
                    output=data.get("output"),
                    error=data.get("error"),
                    steps=list(data.get("steps") or []),
                    progress=float(data.get("progress", 0.0)),
                    logs_url=data.get("logs_url"),
                    artifacts=list(data.get("artifacts") or []),
                )
        except urllib.error.HTTPError as exc:
            return PluginExecutionResult(
                status="FAILED",
                error=f"Plugin returned HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}",
            )
        except Exception as exc:
            return PluginExecutionResult(status="FAILED", error=f"Plugin transport error: {type(exc).__name__}: {exc}")

    def invoke_capability(
        self,
        base_url: str,
        *,
        capability_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        url = _validate_http_url(base_url.rstrip("/") + f"/capabilities/{capability_name}")
        headers = {
            "Authorization": f"Bearer {delegation_token}",
            "X-Request-Id": correlation_id,
            "Content-Type": "application/json",
        }
        req = urllib.request.Request(  # noqa: S310
            url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:  # noqa: S310
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"Plugin capability HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}"
            ) from exc


class FakePluginTransport:
    """In-memory deterministic transport for tests (supports health faults, sync/async ops, and call recording)."""

    def __init__(self) -> None:
        self.health_overrides: dict[str, PluginHealthResult] = {}
        self.operation_handlers: dict[str, Any] = {}
        self.capability_handlers: dict[str, Any] = {}
        self.calls: list[dict[str, Any]] = []

    def health_check(self, base_url: str, *, timeout_seconds: float = 3.0) -> PluginHealthResult:
        if base_url in self.health_overrides:
            return self.health_overrides[base_url]
        return PluginHealthResult(healthy=True, status_code=200, detail="ok")

    def execute_operation(
        self,
        base_url: str,
        *,
        operation_id: str,
        operation_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> PluginExecutionResult:
        self.calls.append(
            {
                "kind": "operation",
                "base_url": base_url,
                "operation_id": operation_id,
                "operation_name": operation_name,
                "payload": payload,
                "delegation_token": delegation_token,
                "correlation_id": correlation_id,
            }
        )
        handler = self.operation_handlers.get(operation_name)
        if handler is not None:
            return handler(operation_id=operation_id, payload=payload, delegation_token=delegation_token)
        return PluginExecutionResult(
            status="SUCCEEDED",
            output={"ok": True, "operation": operation_name, "echo": payload},
            steps=[{"name": "dispatch", "status": "SUCCEEDED"}],
            progress=1.0,
        )

    def invoke_capability(
        self,
        base_url: str,
        *,
        capability_name: str,
        payload: dict[str, Any],
        delegation_token: str,
        correlation_id: str,
        timeout_seconds: float = 10.0,
    ) -> dict[str, Any]:
        self.calls.append(
            {
                "kind": "capability",
                "base_url": base_url,
                "capability_name": capability_name,
                "payload": payload,
                "delegation_token": delegation_token,
                "correlation_id": correlation_id,
            }
        )
        handler = self.capability_handlers.get(capability_name)
        if handler is not None:
            return handler(payload=payload, delegation_token=delegation_token)
        return {"capability": capability_name, "ok": True, "input": payload}
