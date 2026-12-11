"""Purpose-separated key material (one key, one job).

Three secrets protect different trust boundaries and must never be the same value:

- ``SESSION``    – ``SECRET_KEY``: the Core's own signing secret; never leaves the control plane.
- ``DELEGATION`` – ``XGPU_DELEGATION_SECRET``: signs short-lived plugin delegation tokens; it is
  shared with out-of-process plugins, so it must not be able to sign anything else.
- ``VAULT``      – ``XGPU_SECRET_ENCRYPTION_KEY``: master key of the encrypted secret store.

Outside production a missing delegation/vault key falls back to ``SECRET_KEY`` so local stacks and
tests keep working with a single variable. In production (``XGPU_ENV=production``) every key must be
set explicitly, long enough and distinct; :func:`validate_production_keys` fails the startup otherwise.
There is no hard-coded fallback key anywhere.
"""

from __future__ import annotations

import enum

from xgpu.config import Settings

MIN_PRODUCTION_KEY_LENGTH = 32


class KeyPurpose(str, enum.Enum):
    SESSION = "SECRET_KEY"
    DELEGATION = "XGPU_DELEGATION_SECRET"
    VAULT = "XGPU_SECRET_ENCRYPTION_KEY"


class KeyConfigurationError(RuntimeError):
    """Raised when key material is missing, weak or reused across purposes."""


def _explicit(settings: Settings, purpose: KeyPurpose) -> str:
    value = {
        KeyPurpose.SESSION: settings.secret_key,
        KeyPurpose.DELEGATION: settings.delegation_secret,
        KeyPurpose.VAULT: settings.secret_encryption_key,
    }[purpose]
    return (value or "").strip()


def resolve_key(settings: Settings, purpose: KeyPurpose) -> str:
    """Return the key for ``purpose``; dev-only fallback to ``SECRET_KEY``, never a constant."""
    value = _explicit(settings, purpose)
    if value:
        return value
    if settings.is_production:
        raise KeyConfigurationError(f"{purpose.value} must be set when XGPU_ENV=production")
    fallback = _explicit(settings, KeyPurpose.SESSION)
    if not fallback:
        raise KeyConfigurationError(f"{purpose.value} (or SECRET_KEY outside production) must be set")
    return fallback


def production_key_errors(settings: Settings) -> list[str]:
    """Every problem with the key set in production (empty list when fine or not in production)."""
    if not settings.is_production:
        return []
    errors: list[str] = []
    values: dict[KeyPurpose, str] = {}
    for purpose in KeyPurpose:
        value = _explicit(settings, purpose)
        if not value:
            errors.append(f"{purpose.value} must be set when XGPU_ENV=production")
        elif len(value) < MIN_PRODUCTION_KEY_LENGTH:
            errors.append(f"{purpose.value} must be at least {MIN_PRODUCTION_KEY_LENGTH} characters")
        else:
            values[purpose] = value
    purposes = list(values)
    for i, left in enumerate(purposes):
        for right in purposes[i + 1 :]:
            if values[left] == values[right]:
                errors.append(f"{left.value} and {right.value} must be different keys")
    return errors


def validate_production_keys(settings: Settings) -> None:
    errors = production_key_errors(settings)
    if errors:
        raise KeyConfigurationError("; ".join(errors))
