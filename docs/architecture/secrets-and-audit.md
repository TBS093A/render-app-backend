# Runtime Secrets Store & Immutable Audit Trail (G04 + G05)

## Secrets Management (`xgpu/secrets/`, G04)

- **Port & Adapter**: `SecretStore` protocol (`xgpu/secrets/store.py`) decouples secret lifecycle
  from storage backends. The default `EncryptedDatabaseSecretStore` uses `EnvelopeCipher`
  (per-secret random nonce, HKDF-SHA256 subkeys, Encrypt-then-MAC HMAC-SHA256 with AAD binding
  `project_id + name + version`), and can be swapped for Vault / KMS / External Secrets Operator.
- **Key separation** (`xgpu/security/keys.py`): the store's master key is
  `XGPU_SECRET_ENCRYPTION_KEY`, plugin delegation tokens are signed with `XGPU_DELEGATION_SECRET`
  and `SECRET_KEY` stays Core-only. With `XGPU_ENV=production` all three must be set, at least 32
  characters and different, or `create_app` refuses to start. Outside production a missing
  delegation/vault key falls back to `SECRET_KEY`; there is no hard-coded fallback key.
- **Write-only User API**: `/projects/{project_id}/secrets` creates, lists metadata, rotates
  (monotonically incrementing `current_version`), and revokes `SecretRef` handles without ever
  echoing plaintext values.
- **Fenced Attempt-Scoped Read**: Jobs declare only secret names (`jobs.secret_refs`). Agents fetch
  plaintext values at runtime via `POST /agent/v1/attempts/{attempt_id}/secrets`, which requires
  server ownership, active attempt status, and an unexpired lease. After rotation, new attempts
  automatically receive the latest version. The assignment carries the names in `secret_refs`
  (never values); xgpu-agent fetches them before the container starts and exposes each one as an
  environment variable named after the secret in upper case with non-alphanumerics as `_`
  (`hf-token` → `HF_TOKEN`).
- **Masking**: `xgpu/secrets/masking.py` redacts secret values and sensitive keys across attempt
  log tails, failure errors, outbox payloads, and audit records.

## Immutable Audit Trail (`xgpu/audit/`, G05)

- **Dedicated Append-Only Write Path**: `AuditEvent` (`audit_events` table) records `occurred_at`,
  `actor_type`, `actor_id`, `project_id`, `action`, `resource_type`, `resource_id`, correlated
  `request_id` (`X-Request-Id` middleware), and sanitized `before`/`after`/`meta` snapshots.
- **Read-Only Query & Export**: `GET /audit/events` (paginated, scoped to project admins/owners or
  global admins) and `GET /audit/events/export` (NDJSON for SIEM/compliance). No update or delete
  endpoints exist.
