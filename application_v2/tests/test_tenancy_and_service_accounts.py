"""Tests for Organizations, Projects, Tenant Isolation, ServiceAccounts & PATs (G01 + G03)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from starlette.websockets import WebSocketDisconnect

from xgpu.db import SessionLocal
from xgpu.tenancy.models import AccessToken


def _create_org_and_project(api, headers, org_slug: str, proj_slug: str):
    org_resp = api.client.post("/organizations", json={"slug": org_slug, "name": org_slug.title()}, headers=headers)
    assert org_resp.status_code == 201, org_resp.text
    org = org_resp.json()
    proj_resp = api.client.post(
        f"/organizations/{org['id']}/projects",
        json={"slug": proj_slug, "name": proj_slug.title()},
        headers=headers,
    )
    assert proj_resp.status_code == 201, proj_resp.text
    return org, proj_resp.json()


def test_strict_project_tenant_isolation_across_http_ws_and_transfer_refresh(api):
    alice = api.user("alice")
    bob = api.user("bob")
    carol = api.user("carol")
    carol_id = api.user_id(carol)

    _org_a, proj_a = _create_org_and_project(api, alice, "org-alpha", "proj-a")
    _org_b, proj_b = _create_org_and_project(api, bob, "org-beta", "proj-b")

    # Add carol as MEMBER of proj_a
    add_carol = api.client.post(
        f"/projects/{proj_a['id']}/members",
        json={"user_id": carol_id, "role": "MEMBER"},
        headers=alice,
    )
    assert add_carol.status_code == 201, add_carol.text

    # Alice creates a dataset and a 3D model + job inside proj_a
    ds_resp = api.client.post(
        "/datasets",
        json={"name": "alpha-ds", "project_id": proj_a["id"], "is_public": True},
        headers=alice,
    )
    assert ds_resp.status_code == 200, ds_resp.text
    ds_id = ds_resp.json()["id"]

    model_resp = api.client.post(
        "/3d/models",
        json={"name": "scene", "extension": "blend", "size": "1.0", "project_id": proj_a["id"]},
        headers=alice,
    )
    assert model_resp.status_code == 200, model_resp.text
    model = model_resp.json()
    api.storage.put(model["path"], b"blend-bytes")

    job_resp = api.client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1},
            "project_id": proj_a["id"],
        },
        headers=alice,
    )
    assert job_resp.status_code == 201, job_resp.text
    job_id = job_resp.json()["id"]
    assert job_resp.json()["project_id"] == proj_a["id"]

    # Carol (member of proj_a) can see dataset, job, placement and transfer-refresh
    assert api.client.get(f"/datasets/{ds_id}", headers=carol).status_code == 200
    assert api.client.get(f"/jobs/{job_id}", headers=carol).status_code == 200
    assert api.client.post(f"/jobs/{job_id}/transfer-refresh", headers=carol).status_code == 200

    # Bob (member of proj_b only) CANNOT see proj_a's dataset (even with is_public=True), job,
    # placement, transfer-refresh, list filter, or WebSocket events!
    assert api.client.get(f"/datasets/{ds_id}", headers=bob).status_code == 403
    assert api.client.get(f"/jobs/{job_id}", headers=bob).status_code == 403
    assert api.client.get(f"/jobs/{job_id}/placement", headers=bob).status_code == 403
    assert api.client.post(f"/jobs/{job_id}/transfer-refresh", headers=bob).status_code == 403
    assert api.client.get(f"/jobs?project_id={proj_a['id']}", headers=bob).status_code == 403
    assert all(item["id"] != job_id for item in api.client.get("/jobs", headers=bob).json()["items"])

    bob_token = bob["Authorization"].removeprefix("Bearer ")
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with api.client.websocket_connect(f"/jobs/{job_id}/events?token={bob_token}") as ws:
            ws.receive_json()
    assert exc_info.value.code == 4403

    # Mint a project-scoped PAT for carol on proj_a, then remove carol from proj_a -> immediate revocation!
    carol_pat = api.client.post(
        "/tokens/pat",
        json={"name": "carol-ci", "scopes": ["jobs:read", "transfer:refresh"], "project_id": proj_a["id"]},
        headers=carol,
    )
    assert carol_pat.status_code == 201, carol_pat.text
    pat_headers = {"Authorization": f"Bearer {carol_pat.json()['token']}"}
    assert api.client.get(f"/jobs/{job_id}", headers=pat_headers).status_code == 200

    rem = api.client.delete(f"/projects/{proj_a['id']}/members/{carol_id}", headers=alice)
    assert rem.status_code == 200, rem.text
    assert rem.json()["revoked_tokens"] == 1

    # Both carol's project PAT (401 revoked) and carol's human session (403 no longer member) are cut off immediately!
    assert api.client.get(f"/jobs/{job_id}", headers=pat_headers).status_code == 401
    assert api.client.get(f"/jobs/{job_id}", headers=carol).status_code == 403
    assert api.client.post(f"/jobs/{job_id}/transfer-refresh", headers=carol).status_code == 403
    assert proj_b["id"] != proj_a["id"]


def test_service_account_and_scoped_pat_enforce_least_privilege_ttl_and_revocation(api):
    admin = api.login("root", "root-password")
    alice = api.user("alice")
    _org, proj = _create_org_and_project(api, alice, "acme", "ml-prod")

    # Create a model in the project so jobs:submit can submit a real job
    model_resp = api.client.post(
        "/3d/models",
        json={"name": "cube", "extension": "blend", "size": "1.0", "project_id": proj["id"]},
        headers=alice,
    )
    assert model_resp.status_code == 200
    model = model_resp.json()
    api.storage.put(model["path"], b"blend-bytes")

    # 1. Create a ServiceAccount in proj with ONLY jobs:submit scope
    sa_resp = api.client.post(
        f"/projects/{proj['id']}/service-accounts",
        json={"name": "ci-submitter", "description": "GitHub Actions submitter"},
        headers=alice,
    )
    assert sa_resp.status_code == 201, sa_resp.text
    sa = sa_resp.json()

    # ServiceAccount cannot be granted admin:users
    bad_sa_tok = api.client.post(
        f"/projects/{proj['id']}/service-accounts/{sa['id']}/tokens",
        json={"name": "bad", "scopes": ["admin:users"]},
        headers=alice,
    )
    assert bad_sa_tok.status_code == 403

    sa_tok_resp = api.client.post(
        f"/projects/{proj['id']}/service-accounts/{sa['id']}/tokens",
        json={"name": "submit-only", "scopes": ["jobs:submit"], "ttl_seconds": 3600},
        headers=alice,
    )
    assert sa_tok_resp.status_code == 201, sa_tok_resp.text
    sa_token = sa_tok_resp.json()["token"]
    sa_token_id = sa_tok_resp.json()["id"]
    sa_headers = {"Authorization": f"Bearer {sa_token}"}

    # jobs:submit key CAN submit a job into its project
    submit = api.client.post(
        "/jobs",
        json={
            "workload_type": "blender-render",
            "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1},
        },
        headers=sa_headers,
    )
    assert submit.status_code == 201, submit.text
    job_id = submit.json()["id"]
    assert submit.json()["project_id"] == proj["id"]

    # jobs:submit key CANNOT manage users, read jobs, cancel jobs, refresh transfers, or open WS!
    assert api.client.get("/admin/users", headers=sa_headers).status_code == 403
    assert api.client.get(f"/jobs/{job_id}", headers=sa_headers).status_code == 403
    assert api.client.post(f"/jobs/{job_id}/cancel", headers=sa_headers).status_code == 403
    assert api.client.post(f"/jobs/{job_id}/transfer-refresh", headers=sa_headers).status_code == 403
    assert api.client.get("/users/me", headers=sa_headers).status_code == 403

    with pytest.raises(WebSocketDisconnect) as sa_ws_exc:
        with api.client.websocket_connect(f"/jobs/{job_id}/events?token={sa_token}") as ws:
            ws.receive_json()
    assert sa_ws_exc.value.code == 4403

    # Even an ADMIN's PAT with ONLY jobs:submit CANNOT manage users!
    admin_narrow_pat = api.client.post(
        "/tokens/pat",
        json={"name": "admin-submit-only", "scopes": ["jobs:submit"]},
        headers=admin,
    )
    assert admin_narrow_pat.status_code == 201, admin_narrow_pat.text
    narrow_admin_headers = {"Authorization": f"Bearer {admin_narrow_pat.json()['token']}"}
    assert api.client.get("/admin/users", headers=narrow_admin_headers).status_code == 403

    # Verify last_used_at is recorded on the token
    with SessionLocal() as session:
        rec = session.get(AccessToken, sa_token_id)
        assert rec is not None and rec.last_used_at is not None

    # Immediate revocation works instantaneously
    rev = api.client.delete(f"/tokens/{sa_token_id}", headers=alice)
    assert rev.status_code == 200
    assert (
        api.client.post(
            "/jobs",
            json={
                "workload_type": "blender-render",
                "params": {"model_id": model["id"], "frame_start": 1, "frame_end": 1},
            },
            headers=sa_headers,
        ).status_code
        == 401
    )

    # Expired TTL token is rejected immediately
    exp_tok = api.client.post(
        f"/projects/{proj['id']}/service-accounts/{sa['id']}/tokens",
        json={"name": "short-lived", "scopes": ["jobs:read"], "ttl_seconds": 60},
        headers=alice,
    )
    assert exp_tok.status_code == 201
    with SessionLocal() as session:
        rec = session.get(AccessToken, exp_tok.json()["id"])
        rec.expires_at = datetime.utcnow() - timedelta(seconds=5)
        session.commit()
    assert api.client.get(f"/jobs/{job_id}", headers={"Authorization": f"Bearer {exp_tok.json()['token']}"}).status_code == 401
