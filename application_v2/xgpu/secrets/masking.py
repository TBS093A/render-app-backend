"""Secret masking and payload sanitization for logs, errors and audit trails (G04 + G05)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_MARKERS = (
    "secret",
    "password",
    "passwd",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "authorization",
    "ciphertext",
    "plaintext",
    "credential",
    "jit_config",
)


def is_sensitive_key(key: str) -> bool:
    lowered = str(key).lower().strip()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def mask_text(text: str | None, secret_values: Iterable[str] = ()) -> str | None:
    """Replace any occurrence of known secret values in ``text`` with ``[REDACTED]``."""
    if text is None:
        return None
    out = str(text)
    # Longest first prevents partial substring leaks when one secret is a prefix of another
    cleaned = sorted({v for v in secret_values if v and len(v) >= 4}, key=len, reverse=True)
    for value in cleaned:
        if value in out:
            out = out.replace(value, REDACTED)
    return out


def sanitize_payload(data: Any, *, secret_values: Iterable[str] = ()) -> Any:
    """Recursively redact sensitive keys and known secret values from JSON-like payloads."""
    values = tuple(sorted({v for v in secret_values if v and len(v) >= 4}, key=len, reverse=True))
    if data is None:
        return None
    if isinstance(data, str):
        return mask_text(data, values)
    if isinstance(data, dict):
        sanitized: dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            if is_sensitive_key(key_str) or key_str == "value":
                sanitized[key_str] = REDACTED
            else:
                sanitized[key_str] = sanitize_payload(v, secret_values=values)
        return sanitized
    if isinstance(data, (list, tuple)):
        return [sanitize_payload(item, secret_values=values) for item in data]
    return data
