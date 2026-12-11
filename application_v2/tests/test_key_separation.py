"""Purpose-separated keys: delegation, vault and session keys never collapse in production."""

from __future__ import annotations

from dataclasses import replace

import pytest

from xgpu.config import Settings, get_settings
from xgpu.plugins.delegation import issue_delegation_token, verify_delegation_token
from xgpu.secrets.store import build_secret_store
from xgpu.security.keys import (
    KeyConfigurationError,
    KeyPurpose,
    production_key_errors,
    resolve_key,
    validate_production_keys,
)

A, B, C = "a" * 40, "b" * 40, "c" * 40


def _settings(**overrides) -> Settings:
    return replace(get_settings(), **overrides)


def test_dev_falls_back_to_secret_key_but_never_to_a_constant():
    dev = _settings(environment="development", secret_key="s", delegation_secret=None, secret_encryption_key=None)
    assert resolve_key(dev, KeyPurpose.DELEGATION) == "s"
    assert resolve_key(dev, KeyPurpose.VAULT) == "s"

    empty = _settings(environment="development", secret_key="", secret_encryption_key=None)
    with pytest.raises(KeyConfigurationError):
        resolve_key(empty, KeyPurpose.VAULT)
    with pytest.raises(KeyConfigurationError):
        build_secret_store(empty)


def test_production_requires_every_key_explicitly():
    prod = _settings(environment="production", secret_key=A, delegation_secret=None, secret_encryption_key=None)
    with pytest.raises(KeyConfigurationError, match="XGPU_DELEGATION_SECRET"):
        resolve_key(prod, KeyPurpose.DELEGATION)
    errors = production_key_errors(prod)
    assert any("XGPU_DELEGATION_SECRET" in e for e in errors)
    assert any("XGPU_SECRET_ENCRYPTION_KEY" in e for e in errors)


def test_production_rejects_short_and_reused_keys():
    reused = _settings(environment="production", secret_key=A, delegation_secret=A, secret_encryption_key=B)
    assert any("must be different" in e for e in production_key_errors(reused))
    short = _settings(environment="production", secret_key="short", delegation_secret=B, secret_encryption_key=C)
    assert any("at least" in e for e in production_key_errors(short))
    with pytest.raises(KeyConfigurationError):
        validate_production_keys(reused)

    ok = _settings(environment="prod", secret_key=A, delegation_secret=B, secret_encryption_key=C)
    validate_production_keys(ok)
    assert resolve_key(ok, KeyPurpose.VAULT) == C


def test_create_app_fails_fast_in_production_without_keys():
    from xgpu.app import create_app

    with pytest.raises(KeyConfigurationError):
        create_app(_settings(environment="production", secret_key=A, delegation_secret=None))


def test_delegation_signed_with_delegation_secret_not_secret_key(monkeypatch):
    monkeypatch.setenv("XGPU_DELEGATION_SECRET", B)
    get_settings.cache_clear()
    try:
        token = issue_delegation_token(
            audience="xgpu-infra", actor_type="user", actor_id="1", project_id=None, scopes=["infra:read"],
            correlation_id="c-1",
        )
        verify_delegation_token(token, expected_audience="xgpu-infra", secret=B)
        with pytest.raises(Exception):
            verify_delegation_token(token, expected_audience="xgpu-infra", secret=get_settings().secret_key)
    finally:
        monkeypatch.delenv("XGPU_DELEGATION_SECRET")
        get_settings.cache_clear()
