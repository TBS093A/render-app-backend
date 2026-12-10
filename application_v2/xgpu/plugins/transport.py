"""PluginTransport port and HTTP/Fake adapters for out-of-process plugins (PLG02, PLG03, PLG04)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx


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
    """Production HTTP adapter for out-of-process plugins (ADR A01)."""

    def health_check(self, base_url: str, *, timeout_seconds: float = 3.0) -> PluginHealthResult:
        url = base_url.rstrip("/") + "/health"
        try:
            resp = httpx.get(url, timeout=timeout_seconds)
            if resp.status_code == 200:
                body = resp.json() if resp.content else {}
                return PluginHealthResult(
                    healthy=True,
                    status_code=200,
                    detail=body.get("status", "ok"),
                    version=body.get("version"),
                )
            return PluginHealthResult(healthy=False, status_code=resp.status_code, detail=resp.text[:300])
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
        url = base_url.rstrip("/") + "/operations/execute"
        headers = {
            "Authorization": f"Bearer {delegation_token}",
            "X-Request-Id": correlation_id,
        }
        body = {
            "operation_id": operation_id,
            "operation_name": operation_name,
            "input": payload,
        }
        try:
            resp = httpx.post(url, json=body, headers=headers, timeout=timeout_seconds)
            if resp.status_code >= 400:
                return PluginExecutionResult(
                    status="FAILED",
                    error=f"Plugin returned HTTP {resp.status_code}: {resp.text[:300]}",
                )
            data = resp.json()
            return PluginExecutionResult(
                status=str(data.get("status", "RUNNING")),
                output=data.get("output"),
                error=data.get("error"),
                steps=list(data.get("steps") or []),
                progress=float(data.get("progress", 0.0)),
                logs_url=data.get("logs_url"),
                artifacts=list(data.get("artifacts") or []),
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
        url = base_url.rstrip("/") + f"/capabilities/{capability_name}"
        headers = {
            "Authorization": f"Bearer {delegation_token}",
            "X-Request-Id": correlation_id,
        }
        resp = httpx.post(url, json=payload, headers=headers, timeout=timeout_seconds)
        if resp.status_code >= 400:
            raise RuntimeError(f"Plugin capability HTTP {resp.status_code}: {resp.text[:300]}")
        return resp.json()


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
