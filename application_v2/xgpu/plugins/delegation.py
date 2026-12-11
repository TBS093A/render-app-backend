"""Short-lived, audience-pinned, bounded delegation tokens for plugin invocations (PLG03).

Zero third-party dependencies: signed with HMAC-SHA256 over canonical base64url JSON.
Enforces ADR A04:
- Carries distinct ``actor_type``/``actor_id`` (initiator) and ``caller_plugin_id`` (invoking service).
- Scopes are explicitly bounded and NEVER inherited merely by declaring a plugin dependency.
- Audience (``aud``), project (``project_id``), expiry (``exp``), and required scope are strictly
  verified even on direct API calls.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Iterable

from xgpu.config import get_settings
from xgpu.security.keys import KeyPurpose, resolve_key

TOKEN_PREFIX = "xgpu_dlg_v1."


class DelegationError(PermissionError):
    """Raised when a delegation token is malformed, expired, wrong audience, wrong project, or lacks scope."""


@dataclass(frozen=True)
class DelegationClaims:
    iss: str
    aud: str  # target plugin_id
    actor_type: str
    actor_id: str
    caller_plugin_id: str | None
    project_id: int | None
    scopes: tuple[str, ...]
    correlation_id: str
    iat: int
    exp: int

    def has_scopes(self, required: Iterable[str]) -> bool:
        granted = set(self.scopes)
        if "*" in granted:
            return True
        for scope in required:
            if scope in granted:
                continue
            ns, _, _action = scope.partition(":")
            if f"{ns}:*" in granted:
                continue
            return False
        return True


def _signing_key(secret: str | None = None) -> bytes:
    raw = secret if secret is not None else resolve_key(get_settings(), KeyPurpose.DELEGATION)
    return hashlib.sha256(f"xgpu-plugin-delegation-v1:{raw}".encode("utf-8")).digest()


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def bound_scopes(actor_scopes: Iterable[str], requested_scopes: Iterable[str]) -> tuple[str, ...]:
    """Compute the strict intersection of scopes allowed to the initiator and requested for delegation.

    Prevents privilege escalation: a plugin can NEVER mint a scope that the initiator lacks.
    """
    granted = set(actor_scopes)
    req = list(dict.fromkeys(requested_scopes))
    if "*" in granted:
        return tuple(sorted(req))
    allowed: list[str] = []
    for scope in req:
        if scope in granted:
            allowed.append(scope)
            continue
        ns, _, _ = scope.partition(":")
        if f"{ns}:*" in granted:
            allowed.append(scope)
    return tuple(sorted(set(allowed)))


def issue_delegation_token(
    *,
    audience: str,
    actor_type: str,
    actor_id: str,
    project_id: int | None,
    scopes: Iterable[str],
    correlation_id: str,
    caller_plugin_id: str | None = None,
    ttl_seconds: int = 60,
    now_ts: int | None = None,
    secret: str | None = None,
) -> str:
    """Issue a short-lived HMAC-SHA256 signed delegation token pinned to ``audience`` and ``project_id``."""
    if ttl_seconds < 1 or ttl_seconds > 600:
        raise ValueError("Delegation token TTL must be between 1 and 600 seconds")
    iat = int(time.time()) if now_ts is None else int(now_ts)
    payload = {
        "iss": "xgpu-core",
        "aud": audience,
        "actor_type": actor_type,
        "actor_id": str(actor_id),
        "caller_plugin_id": caller_plugin_id,
        "project_id": project_id,
        "scopes": sorted(set(scopes)),
        "correlation_id": correlation_id,
        "iat": iat,
        "exp": iat + ttl_seconds,
    }
    body = _b64u_encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    sig = _b64u_encode(hmac.new(_signing_key(secret), body.encode("ascii"), hashlib.sha256).digest())
    return f"{TOKEN_PREFIX}{body}.{sig}"


def verify_delegation_token(
    token: str,
    *,
    expected_audience: str,
    expected_project_id: int | None = None,
    required_scopes: Iterable[str] = (),
    now_ts: int | None = None,
    secret: str | None = None,
) -> DelegationClaims:
    """Verify signature, expiry, audience, project isolation, and required scopes (PLG03)."""
    if not token or not token.startswith(TOKEN_PREFIX):
        raise DelegationError("Invalid delegation token prefix")
    rest = token[len(TOKEN_PREFIX) :]
    body, sep, sig = rest.partition(".")
    if not sep or not body or not sig:
        raise DelegationError("Malformed delegation token")

    expected_sig = _b64u_encode(hmac.new(_signing_key(secret), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected_sig):
        raise DelegationError("Delegation token signature verification failed")

    try:
        raw = json.loads(_b64u_decode(body).decode("utf-8"))
    except Exception as exc:
        raise DelegationError("Delegation token payload is not valid JSON") from exc

    now = int(time.time()) if now_ts is None else int(now_ts)
    if int(raw.get("exp", 0)) <= now:
        raise DelegationError("Delegation token has expired")
    if raw.get("iss") != "xgpu-core":
        raise DelegationError("Invalid delegation token issuer")
    if raw.get("aud") != expected_audience:
        raise DelegationError(f"Delegation token audience mismatch: expected {expected_audience!r}")
    if expected_project_id is not None and raw.get("project_id") != expected_project_id:
        raise DelegationError("Delegation token project mismatch")

    claims = DelegationClaims(
        iss=str(raw["iss"]),
        aud=str(raw["aud"]),
        actor_type=str(raw["actor_type"]),
        actor_id=str(raw["actor_id"]),
        caller_plugin_id=raw.get("caller_plugin_id"),
        project_id=raw.get("project_id"),
        scopes=tuple(str(s) for s in raw.get("scopes") or ()),
        correlation_id=str(raw.get("correlation_id") or ""),
        iat=int(raw["iat"]),
        exp=int(raw["exp"]),
    )
    req = tuple(required_scopes)
    if req and not claims.has_scopes(req):
        raise DelegationError(f"Delegation token missing required scope(s): {', '.join(req)}")
    return claims
