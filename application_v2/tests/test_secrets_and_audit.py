"""Tests for SecretStore encryption/rotation/masking and immutable Audit Trail (G04 + G05)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from xgpu.db import SessionLocal
from xgpu.events.outbox import OutboxEvent, job_topic
from xgpu.jobs.models import Attempt
from xgpu.secrets.masking import REDACTED, sanitize_payload
from xgpu.secrets.store import EnvelopeCipher, SecretDecryptionError


def _make_project(api, headers, slug: str = "sec-proj") -> dict:
    org = api.client.post("/organizations", json={"slug": f"org-{slug}", "name": slug}, headers=headers).json()
    proj = api.client.post(
        f"/organizations/{org['id']}/projects",
        json={"slug": slug, "name": slug},
        headers=headers,
    ).json()
    return proj


# --- Unit tests: EnvelopeCipher & sanitization ---------------------------------------------------


def test_envelope_cipher_authenticates_ciphertext_and_aad_binding():
    cipher = EnvelopeCipher("super-strong-master-key")
    ct = cipher.encrypt("hf_secret_value_12345", aad="xgpu:project=1:secret=hf:v=1")
    assert "hf_secret_value_12345" not in ct
    assert cipher.decrypt(ct, aad="xgpu:project=1:secret=hf:v=1") == "hf_secret_value_12345"

    # Cross-project or cross-version transplant fails AAD authentication
    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(ct, aad="xgpu:project=2:secret=hf:v=1")
    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(ct, aad="xgpu:project=1:secret=hf:v=2")

    # Corrupted ciphertext fails MAC check
    tampered = ct[:-4] + ("AAAA" if ct[-4:] != "AAAA" else "BBBB")
    with pytest.raises(SecretDecryptionError):
        cipher.decrypt(tampered, aad="xgpu:project=1:secret=hf:v=1")


def test_sanitize_payload_redacts_sensitive_keys_and_known_values():
    raw = {
        "note": "using key sk-live-999999 inside text",
        "password": "my-password",
        "nested": {"api_token": "tok_abc", "safe": "ok"},
    }
    clean = sanitize_payload(raw, secret_values=("sk-live-999999",))
    assert clean["password"] == REDACTED
    assert clean["nested"]["api_token"] == REDACTED
    assert clean["nested"]["safe"] == "ok"
    assert "sk-live-999999" not in clean["note"]
    assert REDACTED in clean["note"]


# --- Integration tests: G04 Secret lifecycle, rotation, attempt fencing & log/error masking ------


def test_secrets_lifecycle_attempt_fencing_rotation_and_log_error_masking(api):
    alice = api.user("alice")
    bob = api.user("bob")
    proj = _make_project(api, alice, "vault-proj")
    secret_v1 = "hf_live_secret_alpha_987654"
    secret_v2 = "hf_live_secret_beta_123456"

    # Create project secret -> API response NEVER echoes plaintext value
    create_resp = api.client.post(
        f"/projects/{proj['id']}/secrets",
        json={"name": "hf-token", "value": secret_v1, "kind": "ENV_VAR"},
        headers={**alice, "X-Request-Id": "req-secret-create-1"},
    )
    assert create_resp.status_code == 201, create_resp.text
    assert secret_v1 not in create_resp.text
    secret_id = create_resp.json()["id"]
    assert create_resp.json()["current_version"] == 1

    # Bob (non-member) cannot list or manage secrets
    assert api.client.get(f"/projects/{proj['id']}/secrets", headers=bob).status_code == 403

    # Submit a job referencing ONLY the secret name ("hf-token"), never the value
    model_resp = api.client.post(
        "/3d/models",
        json={"name": "scene", "extension": "blend", "size": "1.0", "project_id": proj["id"]},
        headers=alice,
    )
    model = model_resp.json()
    api.storage.put(model["path"], b"blend")
    job_resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1},
            "project_id": proj["id"],
            "secret_refs": ["hf-token"],
        },
        headers=alice,
    )
    assert job_resp.status_code == 201, job_resp.text
    assert secret_v1 not in job_resp.text
    job_id = job_resp.json()["id"]
    assert job_resp.json()["secret_refs"] == ["hf-token"]

    # Place job on alice's node; bob's foreign node CANNOT read the attempt's secrets!
    own_node = api.server(alice, capabilities=["blender-render"])
    foreign_node = api.server(bob, capabilities=["blender-render"])
    assert api.schedule().assigned == 1
    (assignment,) = api.heartbeat(own_node)["assignments"]
    attempt_id = assignment["attempt_id"]
    # the assignment names the secrets (never their values): the agent fetches them for the attempt
    assert assignment["secret_refs"] == ["hf-token"]
    assert secret_v1 not in str(assignment)

    # Foreign server -> 404
    assert (
        api.client.post(f"/agent/v1/attempts/{attempt_id}/secrets", headers=foreign_node["agent"]).status_code == 404
    )

    # Assigned server with valid lease -> gets v1 value
    sec_resp = api.client.post(f"/agent/v1/attempts/{attempt_id}/secrets", headers=own_node["agent"])
    assert sec_resp.status_code == 200, sec_resp.text
    assert sec_resp.json()["secrets"]["hf-token"]["version"] == 1
    assert sec_resp.json()["secrets"]["hf-token"]["value"] == secret_v1

    # Agent logs and failure error accidentally containing secret_v1 MUST be masked!
    api.event(
        own_node,
        attempt_id,
        status="RUNNING",
        log_lines=[f"Downloading model with Authorization: Bearer {secret_v1}"],
    )
    api.event(
        own_node,
        attempt_id,
        status="FAILED",
        error=f"401 Unauthorized for token {secret_v1}",
    )

    with SessionLocal() as session:
        att = session.get(Attempt, attempt_id)
        assert att is not None
        assert secret_v1 not in (att.log_tail or "")
        assert REDACTED in (att.log_tail or "")
        assert secret_v1 not in (att.error or "")
        assert REDACTED in (att.error or "")
        events = session.query(OutboxEvent).filter(OutboxEvent.topic == job_topic(job_id)).all()
        for ev in events:
            assert secret_v1 not in json.dumps(ev.payload)

    # Terminal attempt cannot fetch secrets anymore -> 409
    assert api.client.post(f"/agent/v1/attempts/{attempt_id}/secrets", headers=own_node["agent"]).status_code == 409

    # Rotate secret to v2 -> retry attempt automatically gets v2!
    rot_resp = api.client.post(
        f"/projects/{proj['id']}/secrets/{secret_id}/rotate",
        json={"value": secret_v2},
        headers={**alice, "X-Request-Id": "req-secret-rotate-2"},
    )
    assert rot_resp.status_code == 200, rot_resp.text
    assert rot_resp.json()["current_version"] == 2
    assert secret_v2 not in rot_resp.text

    assert api.schedule().assigned == 1
    (assignment2,) = api.heartbeat(own_node)["assignments"]
    attempt2_id = assignment2["attempt_id"]
    sec_resp2 = api.client.post(f"/agent/v1/attempts/{attempt2_id}/secrets", headers=own_node["agent"])
    assert sec_resp2.status_code == 200
    assert sec_resp2.json()["secrets"]["hf-token"]["version"] == 2
    assert sec_resp2.json()["secrets"]["hf-token"]["value"] == secret_v2

    # Expired lease is refused (409)
    with SessionLocal() as session:
        att2 = session.get(Attempt, attempt2_id)
        att2.lease_expires_at = datetime.utcnow() - timedelta(seconds=10)
        session.commit()
    assert api.client.post(f"/agent/v1/attempts/{attempt2_id}/secrets", headers=own_node["agent"]).status_code == 409


# --- Integration tests: G05 Immutable Audit Trail & NDJSON Export --------------------------------


def test_audit_trail_records_policy_key_and_secret_changes_without_leaking_secrets(api):
    alice = api.user("alice")
    bob = api.user("bob")
    bob_id = api.user_id(bob)
    proj = _make_project(api, alice, "audit-proj")

    # 1. Secret creation + rotation with correlated X-Request-Id
    sec_val = "top_secret_audit_check_7777"
    s_resp = api.client.post(
        f"/projects/{proj['id']}/secrets",
        json={"name": "registry-key", "value": sec_val, "kind": "REGISTRY_CREDENTIALS"},
        headers={**alice, "X-Request-Id": "corr-001"},
    )
    assert s_resp.status_code == 201
    assert s_resp.headers["X-Request-Id"] == "corr-001"
    secret_id = s_resp.json()["id"]

    api.client.post(
        f"/projects/{proj['id']}/secrets/{secret_id}/rotate",
        json={"value": "rotated_secret_audit_check_8888"},
        headers={**alice, "X-Request-Id": "corr-002"},
    )

    # 2. Membership + PAT issuance + revocation
    api.client.post(
        f"/projects/{proj['id']}/members",
        json={"user_id": bob_id, "role": "VIEWER"},
        headers={**alice, "X-Request-Id": "corr-003"},
    )
    pat = api.client.post(
        "/tokens/pat",
        json={"name": "ci-pat", "scopes": ["jobs:read"], "project_id": proj["id"]},
        headers={**alice, "X-Request-Id": "corr-004"},
    ).json()
    api.client.delete(f"/tokens/{pat['id']}", headers={**alice, "X-Request-Id": "corr-005"})

    # 3. Pool policy update
    pool = api.client.post(
        "/pools",
        json={"name": "audited-pool", "access_policy": "OPEN"},
        headers=alice,
    ).json()
    api.client.put(
        f"/pools/{pool['id']}",
        json={"access_policy": "RESTRICTED"},
        headers={**alice, "X-Request-Id": "corr-006"},
    )

    # Query project audit trail as project OWNER (alice)
    audit_resp = api.client.get(f"/audit/events?project_id={proj['id']}", headers=alice)
    assert audit_resp.status_code == 200, audit_resp.text
    items = audit_resp.json()["items"]
    actions = {item["action"] for item in items}
    assert {"secret.created", "secret.rotated", "project.member.added", "token.issued", "token.revoked"}.issubset(
        actions
    )
    # Correlated request_id present and ZERO plaintext secrets anywhere in audit trail!
    assert any(item["request_id"] == "corr-001" for item in items)
    assert sec_val not in audit_resp.text
    assert "rotated_secret_audit_check_8888" not in audit_resp.text
    assert pat["token"] not in audit_resp.text

    # Pool policy audit event exists for alice's actor
    pool_audit = api.client.get("/audit/events?action=pool.policy.updated", headers=alice)
    assert pool_audit.status_code == 200
    assert len(pool_audit.json()["items"]) == 1
    assert pool_audit.json()["items"][0]["request_id"] == "corr-006"

    # Regular project VIEWER (bob) cannot view project audit logs (403)
    assert api.client.get(f"/audit/events?project_id={proj['id']}", headers=bob).status_code == 403

    # Immutability: nobody can DELETE or PUT audit events (405 / 404)
    assert api.client.delete("/audit/events", headers=alice).status_code == 405
    assert api.client.put(f"/audit/events/{items[0]['id']}", json={}, headers=alice).status_code == 404

    # NDJSON export produces valid line-delimited JSON
    export_resp = api.client.get(f"/audit/events/export?project_id={proj['id']}", headers=alice)
    assert export_resp.status_code == 200
    assert export_resp.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(line) for line in export_resp.text.strip().splitlines()]
    assert len(lines) >= 5
