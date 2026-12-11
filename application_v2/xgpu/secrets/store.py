"""SecretStore port and authenticated-encryption PostgreSQL adapter (G04).

Swappable behind ``SecretStore`` Protocol so Vault, AWS/GCP KMS or External Secrets Operator can
replace the local encrypted DB adapter without changing job submission, agent API or audit logic.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets as py_secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy.orm import Session

from xgpu.config import Settings, get_settings
from xgpu.security.keys import KeyPurpose, resolve_key
from xgpu.secrets.models import SecretKind, SecretRef, SecretVersion

_ENVELOPE_VERSION = b"v1"
_NONCE_BYTES = 16
_MAC_BYTES = 32


class SecretDecryptionError(Exception):
    """Raised when ciphertext integrity or AAD binding fails verification."""


@dataclass(frozen=True)
class ResolvedSecret:
    """Plaintext secret material returned ONLY to an authorized attempt at runtime."""

    name: str
    kind: SecretKind
    version: int
    value: str


class SecretStore(Protocol):
    """Port for storing, rotating and resolving project-scoped secrets."""

    def create(
        self,
        db: Session,
        *,
        project_id: int,
        name: str,
        value: str,
        kind: SecretKind = SecretKind.GENERIC,
        description: str | None = None,
        actor: str | None = None,
    ) -> SecretRef: ...

    def rotate(
        self,
        db: Session,
        secret_ref: SecretRef,
        *,
        new_value: str,
        actor: str | None = None,
    ) -> SecretRef: ...

    def resolve_latest(self, db: Session, *, project_id: int, name: str) -> ResolvedSecret | None: ...

    def revoke(self, db: Session, secret_ref: SecretRef, now: datetime | None = None) -> None: ...


class EnvelopeCipher:
    """Zero-dependency authenticated Encrypt-then-MAC cipher with per-secret random nonce and AAD.

    Derives independent 256-bit encryption and MAC keys per message via HKDF-SHA256 from the
    configured master key + random 128-bit nonce, streams ciphertext with SHA-256 counter blocks,
    and authenticates ``(version || nonce || aad || ciphertext)`` with HMAC-SHA256.
    """

    def __init__(self, master_secret: str, key_id: str = "local-v1") -> None:
        if not master_secret:
            raise ValueError("Master secret encryption key must not be empty")
        self.key_id = key_id
        self._root_key = hmac.new(b"xgpu-secret-store-root-v1", master_secret.encode("utf-8"), hashlib.sha256).digest()

    def _derive_subkeys(self, nonce: bytes) -> tuple[bytes, bytes]:
        enc_key = hmac.new(self._root_key, b"enc:" + nonce, hashlib.sha256).digest()
        mac_key = hmac.new(self._root_key, b"mac:" + nonce, hashlib.sha256).digest()
        return enc_key, mac_key

    @staticmethod
    def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
        out = bytearray()
        counter = 0
        while len(out) < length:
            block = hmac.new(enc_key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
            out.extend(block)
            counter += 1
        return bytes(out[:length])

    def encrypt(self, plaintext: str, *, aad: str) -> str:
        nonce = py_secrets.token_bytes(_NONCE_BYTES)
        enc_key, mac_key = self._derive_subkeys(nonce)
        raw = plaintext.encode("utf-8")
        stream = self._keystream(enc_key, nonce, len(raw))
        ciphertext = bytes(a ^ b for a, b in zip(raw, stream))
        aad_bytes = aad.encode("utf-8")
        mac = hmac.new(
            mac_key,
            _ENVELOPE_VERSION + nonce + len(aad_bytes).to_bytes(4, "big") + aad_bytes + ciphertext,
            hashlib.sha256,
        ).digest()
        packed = _ENVELOPE_VERSION + nonce + mac + ciphertext
        return base64.urlsafe_b64encode(packed).decode("ascii")

    def decrypt(self, token: str, *, aad: str) -> str:
        try:
            packed = base64.urlsafe_b64decode(token.encode("ascii"))
        except Exception as exc:
            raise SecretDecryptionError("Malformed ciphertext encoding") from exc
        header_len = len(_ENVELOPE_VERSION) + _NONCE_BYTES + _MAC_BYTES
        if len(packed) < header_len or packed[: len(_ENVELOPE_VERSION)] != _ENVELOPE_VERSION:
            raise SecretDecryptionError("Unsupported secret envelope version")
        offset = len(_ENVELOPE_VERSION)
        nonce = packed[offset : offset + _NONCE_BYTES]
        offset += _NONCE_BYTES
        mac = packed[offset : offset + _MAC_BYTES]
        ciphertext = packed[offset + _MAC_BYTES :]
        enc_key, mac_key = self._derive_subkeys(nonce)
        aad_bytes = aad.encode("utf-8")
        expected_mac = hmac.new(
            mac_key,
            _ENVELOPE_VERSION + nonce + len(aad_bytes).to_bytes(4, "big") + aad_bytes + ciphertext,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(mac, expected_mac):
            raise SecretDecryptionError("Secret authentication tag mismatch")
        stream = self._keystream(enc_key, nonce, len(ciphertext))
        raw = bytes(a ^ b for a, b in zip(ciphertext, stream))
        return raw.decode("utf-8")


def _aad(project_id: int, name: str, version: int) -> str:
    return f"xgpu:project={project_id}:secret={name}:v={version}"


class EncryptedDatabaseSecretStore:
    """Default SecretStore adapter encrypting secret versions at rest in PostgreSQL."""

    def __init__(self, cipher: EnvelopeCipher) -> None:
        self._cipher = cipher

    def create(
        self,
        db: Session,
        *,
        project_id: int,
        name: str,
        value: str,
        kind: SecretKind = SecretKind.GENERIC,
        description: str | None = None,
        actor: str | None = None,
    ) -> SecretRef:
        now = datetime.utcnow()
        ref = SecretRef(
            project_id=project_id,
            name=name,
            kind=kind,
            description=description,
            current_version=1,
            created_by_actor=actor,
            created_at=now,
            updated_at=now,
        )
        db.add(ref)
        db.flush()
        ciphertext = self._cipher.encrypt(value, aad=_aad(project_id, name, 1))
        db.add(
            SecretVersion(
                secret_id=ref.id,
                version=1,
                ciphertext=ciphertext,
                key_id=self._cipher.key_id,
                created_by_actor=actor,
                created_at=now,
            )
        )
        db.flush()
        return ref

    def rotate(
        self,
        db: Session,
        secret_ref: SecretRef,
        *,
        new_value: str,
        actor: str | None = None,
    ) -> SecretRef:
        now = datetime.utcnow()
        next_ver = (secret_ref.current_version or 0) + 1
        ciphertext = self._cipher.encrypt(new_value, aad=_aad(secret_ref.project_id, secret_ref.name, next_ver))
        db.add(
            SecretVersion(
                secret_id=secret_ref.id,
                version=next_ver,
                ciphertext=ciphertext,
                key_id=self._cipher.key_id,
                created_by_actor=actor,
                created_at=now,
            )
        )
        secret_ref.current_version = next_ver
        secret_ref.updated_at = now
        db.flush()
        return secret_ref

    def resolve_latest(self, db: Session, *, project_id: int, name: str) -> ResolvedSecret | None:
        ref = (
            db.query(SecretRef)
            .filter(
                SecretRef.project_id == project_id,
                SecretRef.name == name,
                SecretRef.revoked_at.is_(None),
            )
            .first()
        )
        if ref is None:
            return None
        ver = (
            db.query(SecretVersion)
            .filter(
                SecretVersion.secret_id == ref.id,
                SecretVersion.version == ref.current_version,
                SecretVersion.revoked_at.is_(None),
            )
            .first()
        )
        if ver is None:
            return None
        plaintext = self._cipher.decrypt(ver.ciphertext, aad=_aad(project_id, ref.name, ver.version))
        return ResolvedSecret(name=ref.name, kind=ref.kind, version=ver.version, value=plaintext)

    def revoke(self, db: Session, secret_ref: SecretRef, now: datetime | None = None) -> None:
        now = now or datetime.utcnow()
        secret_ref.revoked_at = now
        db.query(SecretVersion).filter(
            SecretVersion.secret_id == secret_ref.id, SecretVersion.revoked_at.is_(None)
        ).update({"revoked_at": now}, synchronize_session=False)


def build_secret_store(settings: Settings | None = None) -> EncryptedDatabaseSecretStore:
    master = resolve_key(settings or get_settings(), KeyPurpose.VAULT)
    return EncryptedDatabaseSecretStore(EnvelopeCipher(master))
