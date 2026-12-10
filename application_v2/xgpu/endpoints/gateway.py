"""Inference Application Gateway: Scoped Consumer Keys, Per-Consumer Rate/Token/Concurrency Limits & Retention (Stage S1: I05).

Design invariants (per I05):
- Application inference keys are strictly scoped to ``inference:invoke`` on a single endpoint and
  CANNOT read datasets, submit training jobs, or manage endpoints.
- Rotating a consumer's key invalidates only that consumer's old secret without impacting any other
  consumer or tenant.
- Per-consumer RPM, TPM (token budget), and concurrency limits plus endpoint backlog caps fail fast
  with ``RateLimitExceededError`` (HTTP 429) without blocking or starving other tenants.
- Prompt/response retention policy (``ZERO_RETENTION``, ``REDACTED_METADATA_ONLY``, ``FULL``) is
  enforced consistently while still preserving request billing/token accounting.
"""

from __future__ import annotations

import enum
import hashlib
import secrets
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any


class RetentionPolicy(str, enum.Enum):
    ZERO_RETENTION = "ZERO_RETENTION"
    REDACTED_METADATA_ONLY = "REDACTED_METADATA_ONLY"
    FULL = "FULL"


INFERENCE_INVOKE_SCOPE = "inference:invoke"


@dataclass(frozen=True)
class ConsumerLimits:
    max_requests_per_minute: int = 60
    max_tokens_per_minute: int = 100_000
    max_concurrent_requests: int = 8
    max_endpoint_backlog: int = 128


@dataclass
class EndpointConsumerKey:
    key_id: str
    endpoint_id: str
    project_id: int
    consumer_id: str
    secret_hash: str
    scopes: frozenset[str] = frozenset({INFERENCE_INVOKE_SCOPE})
    limits: ConsumerLimits = field(default_factory=ConsumerLimits)
    retention_policy: RetentionPolicy = RetentionPolicy.REDACTED_METADATA_ONLY
    revoked: bool = False
    rotated_from_key_id: str | None = None
    created_at: datetime = field(default_factory=datetime.utcnow)

    def allows_scope(self, scope: str) -> bool:
        return (not self.revoked) and (scope in self.scopes)


class ConsumerAuthError(PermissionError):
    """Raised on invalid, revoked, cross-endpoint, or insufficient-scope inference key."""


class RateLimitExceededError(RuntimeError):
    """Raised when a consumer hits RPM, TPM, concurrency, or backlog limits (maps to HTTP 429)."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1, code: str = "rate_limit_exceeded") -> None:
        super().__init__(message)
        self.status_code = 429
        self.retry_after_seconds = retry_after_seconds
        self.code = code


@dataclass
class ConsumerUsageAccount:
    consumer_id: str
    endpoint_id: str
    total_requests: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0


def _hash_secret(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def apply_retention_policy(payload: dict[str, Any] | None, policy: RetentionPolicy) -> dict[str, Any] | None:
    """Sanitize prompt/response payload according to configured retention policy (I05)."""
    if payload is None:
        return None
    if policy == RetentionPolicy.ZERO_RETENTION:
        return None
    if policy == RetentionPolicy.REDACTED_METADATA_ONLY:
        return {
            "redacted": True,
            "field_keys": sorted(payload.keys()),
            "byte_length": len(str(payload).encode("utf-8")),
        }
    return dict(payload)


class InferenceGateway:
    """Scoped inference API key store, per-consumer limiter, and billing accountant (I05)."""

    def __init__(self) -> None:
        self._keys_by_id: dict[str, EndpointConsumerKey] = {}
        self._key_id_by_hash: dict[str, str] = {}
        self._req_window: dict[str, deque[datetime]] = {}
        self._tok_window: dict[str, deque[tuple[datetime, int]]] = {}
        self._inflight: dict[str, int] = {}
        self._usage: dict[tuple[str, str], ConsumerUsageAccount] = {}

    def issue_key(
        self,
        *,
        endpoint_id: str,
        project_id: int,
        consumer_id: str,
        limits: ConsumerLimits | None = None,
        retention_policy: RetentionPolicy = RetentionPolicy.REDACTED_METADATA_ONLY,
        now: datetime | None = None,
    ) -> tuple[EndpointConsumerKey, str]:
        """Issue a scoped ``inference:invoke`` key bound to a single endpoint and consumer."""
        raw_secret = f"xgpu_inf_{secrets.token_urlsafe(24)}"
        secret_hash = _hash_secret(raw_secret)
        key = EndpointConsumerKey(
            key_id=f"infk-{uuid.uuid4().hex[:12]}",
            endpoint_id=endpoint_id,
            project_id=project_id,
            consumer_id=consumer_id,
            secret_hash=secret_hash,
            scopes=frozenset({INFERENCE_INVOKE_SCOPE}),
            limits=limits or ConsumerLimits(),
            retention_policy=retention_policy,
            created_at=now or datetime.utcnow(),
        )
        self._keys_by_id[key.key_id] = key
        self._key_id_by_hash[secret_hash] = key.key_id
        return key, raw_secret

    def rotate_key(self, key_id: str, *, now: datetime | None = None) -> tuple[EndpointConsumerKey, str]:
        """Rotate one consumer's key in isolation; revokes old key and never touches other consumers."""
        old = self._keys_by_id.get(key_id)
        if old is None:
            raise KeyError(f"Unknown consumer key {key_id!r}")
        old.revoked = True
        new_key, raw_secret = self.issue_key(
            endpoint_id=old.endpoint_id,
            project_id=old.project_id,
            consumer_id=old.consumer_id,
            limits=old.limits,
            retention_policy=old.retention_policy,
            now=now,
        )
        new_key.rotated_from_key_id = old.key_id
        return new_key, raw_secret

    def authenticate(self, raw_secret: str, *, required_scope: str = INFERENCE_INVOKE_SCOPE) -> EndpointConsumerKey:
        key_id = self._key_id_by_hash.get(_hash_secret(raw_secret))
        if key_id is None:
            raise ConsumerAuthError("Invalid inference API key")
        key = self._keys_by_id[key_id]
        if key.revoked:
            raise ConsumerAuthError("Inference API key has been revoked or rotated")
        if not key.allows_scope(required_scope):
            raise ConsumerAuthError(
                f"Inference API key is strictly scoped to {sorted(key.scopes)}; scope {required_scope!r} denied"
            )
        return key

    def admit_invoke(
        self,
        *,
        raw_secret: str,
        endpoint_id: str,
        estimated_tokens: int = 1,
        current_endpoint_backlog: int = 0,
        now: datetime | None = None,
    ) -> EndpointConsumerKey:
        """Authenticate and enforce per-consumer RPM/TPM/concurrency and backlog isolation (I05)."""
        ts = now or datetime.utcnow()
        key = self.authenticate(raw_secret, required_scope=INFERENCE_INVOKE_SCOPE)
        if key.endpoint_id != endpoint_id:
            raise ConsumerAuthError(
                f"Key {key.key_id} is scoped to endpoint {key.endpoint_id!r}, not {endpoint_id!r}"
            )
        lim = key.limits
        if current_endpoint_backlog >= lim.max_endpoint_backlog:
            raise RateLimitExceededError(
                f"Endpoint {endpoint_id} backlog limit ({lim.max_endpoint_backlog}) reached",
                retry_after_seconds=2,
                code="backlog_limit_exceeded",
            )

        bucket = f"{endpoint_id}:{key.consumer_id}"
        cutoff = ts - timedelta(seconds=60)

        # Sliding-window RPM check (isolated per consumer)
        req_q = self._req_window.setdefault(bucket, deque())
        while req_q and req_q[0] <= cutoff:
            req_q.popleft()
        if len(req_q) >= lim.max_requests_per_minute:
            raise RateLimitExceededError(
                f"Consumer {key.consumer_id!r} exceeded {lim.max_requests_per_minute} RPM",
                retry_after_seconds=5,
                code="rpm_exceeded",
            )

        # Sliding-window TPM check (isolated per consumer)
        tok_q = self._tok_window.setdefault(bucket, deque())
        while tok_q and tok_q[0][0] <= cutoff:
            tok_q.popleft()
        used_tokens = sum(t for _, t in tok_q)
        if used_tokens + max(0, estimated_tokens) > lim.max_tokens_per_minute:
            raise RateLimitExceededError(
                f"Consumer {key.consumer_id!r} exceeded {lim.max_tokens_per_minute} TPM",
                retry_after_seconds=5,
                code="tpm_exceeded",
            )

        # Per-consumer concurrency cap (never blocks other tenants)
        active = self._inflight.get(bucket, 0)
        if active >= lim.max_concurrent_requests:
            raise RateLimitExceededError(
                f"Consumer {key.consumer_id!r} exceeded max concurrency ({lim.max_concurrent_requests})",
                retry_after_seconds=1,
                code="concurrency_exceeded",
            )

        req_q.append(ts)
        tok_q.append((ts, max(0, estimated_tokens)))
        self._inflight[bucket] = active + 1
        return key

    def complete_invoke(
        self,
        *,
        key: EndpointConsumerKey,
        input_tokens: int,
        output_tokens: int,
        prompt_payload: dict[str, Any] | None = None,
        response_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Release concurrency slot, record consumer billing counters, and apply retention policy."""
        bucket = f"{key.endpoint_id}:{key.consumer_id}"
        self._inflight[bucket] = max(0, self._inflight.get(bucket, 0) - 1)
        acct = self._usage.setdefault(
            (key.endpoint_id, key.consumer_id),
            ConsumerUsageAccount(consumer_id=key.consumer_id, endpoint_id=key.endpoint_id),
        )
        acct.total_requests += 1
        acct.total_input_tokens += max(0, int(input_tokens))
        acct.total_output_tokens += max(0, int(output_tokens))
        return {
            "stored_prompt": apply_retention_policy(prompt_payload, key.retention_policy),
            "stored_response": apply_retention_policy(response_payload, key.retention_policy),
            "retention_policy": key.retention_policy.value,
            "billed_tokens": max(0, int(input_tokens)) + max(0, int(output_tokens)),
        }

    def usage_for(self, endpoint_id: str, consumer_id: str) -> ConsumerUsageAccount:
        return self._usage.get(
            (endpoint_id, consumer_id),
            ConsumerUsageAccount(consumer_id=consumer_id, endpoint_id=endpoint_id),
        )
