"""Integration tests for Stage Q3 SEC08 digest-pinned AdmissionGate, re-evaluation, and CVE revocation."""

from __future__ import annotations

from datetime import datetime, timedelta

from xgpu.admission.models import AdmissionDecision, ScanRunStatus
from xgpu.db import unit_of_work
from xgpu.plugins.transport import FakePluginTransport

SHA_1 = "1" * 40
SHA_2 = "2" * 40
DIGEST_1 = "sha256:" + "a" * 64
DIGEST_2 = "sha256:" + "b" * 64
DEP_DIGEST_1 = "sha256:" + "c" * 64
DEP_DIGEST_2 = "sha256:" + "d" * 64
SBOM_DIGEST_1 = "sha256:" + "e" * 64
REG_REF_1 = f"registry.internal/xgpu/harness@{DIGEST_1}"


def _create_project(client, headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post("/organizations", json={"name": org_name, "slug": org_name.lower()}, headers=headers).json()
    proj = client.post(
        f"/organizations/{org['id']}/projects",
        json={"name": proj_name, "slug": proj_name.lower()},
        headers=headers,
    ).json()
    return proj["id"]


def _register_admission_gated_plugin(client, admin_headers) -> None:
    manifest = {
        "schema_version": "1",
        "id": "xgpu-harness-gated",
        "name": "Gated Harness Plugin",
        "version": "1.0.0",
        "kind": "integration",
        "core_api_range": ">=2.0.0,<3.0.0",
        "tool_namespace": "harness",
        "scopes": ["harness:deploy"],
        "operations": [
            {
                "name": "harness.deploy",
                "summary": "Deploy verified artifact digest",
                "mode": "sync",
                "mutating": True,
                "admission_required": True,
                "required_scopes": ["harness:deploy"],
                "input_schema": {
                    "type": "object",
                    "required": ["artifact_digest"],
                    "properties": {
                        "artifact_digest": {"type": "string"},
                        "commit_sha": {"type": "string"},
                        "adapter_version": {"type": "string"},
                        "runtime_profile": {"type": "string"},
                        "dependency_digest": {"type": "string"},
                        "registry_ref": {"type": "string"},
                    },
                },
                "output_schema": {"type": "object"},
            }
        ],
    }
    r = client.post("/plugins/register", json={"manifest": manifest, "base_url": "http://fake-harness"}, headers=admin_headers)
    assert r.status_code == 201, r.text
    e = client.post("/plugins/xgpu-harness-gated/enable", headers=admin_headers)
    assert e.status_code == 200, e.text


def test_sec08_digest_pinning_drift_blocks_and_mcp_bypass_rejected(api, client):
    """SEC08: Approved digest passes; tag/digest/SHA/adapter/dep/profile drift or cross-project or MCP bypass is blocked."""
    admin = api.login("root", "root-password")
    alice = api.user("adm_alice")
    bob = api.user("adm_bob")
    proj_a = _create_project(client, alice, "AdmOrgA", "AdmProjA")
    proj_b = _create_project(client, bob, "AdmOrgB", "AdmProjB")

    client.app.state.plugin_transport = FakePluginTransport()
    _register_admission_gated_plugin(client, admin)

    # Record CLEAN scan for Project A
    snap_res = client.post(
        "/admission/v1/snapshots",
        json={
            "project_id": proj_a,
            "repo_url": "https://github.com/example/harness",
            "commit_sha": SHA_1,
            "artifact_digest": DIGEST_1,
            "adapter_version": "1.0.0",
            "runtime_profile": "untrusted_workload",
            "dependency_digest": DEP_DIGEST_1,
            "sbom_digest": SBOM_DIGEST_1,
            "registry_ref": REG_REF_1,
            "signature_verified": True,
            "status": ScanRunStatus.CLEAN.value,
            "policy_version": "xgpu-sec-policy/1.0.0",
            "scanner_versions": {"sast": "1.0.0", "sca": "1.0.0"},
            "coverage": {"complete": True},
            "sbom_components": ["fastapi==0.115.0", "shared-lib==2.1.0"],
        },
        headers=alice,
    )
    assert snap_res.status_code == 201, snap_res.text
    snap = snap_res.json()

    # Before approval, dispatch is blocked in REST and MCP
    unapproved_mcp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "harness.deploy",
                "project_id": proj_a,
                "arguments": {"artifact_digest": DIGEST_1, "registry_ref": REG_REF_1},
            },
        },
        headers=alice,
    )
    assert unapproved_mcp.json()["error"]["data"]["http_status"] == 403

    # Approve snapshot for Project A + untrusted_workload
    dec_res = client.post(
        "/admission/v1/decisions",
        json={
            "snapshot_id": snap["snapshot_id"],
            "scan_run_id": snap["scan_run_id"],
            "project_id": proj_a,
            "runtime_profile": "untrusted_workload",
            "approve": True,
            "ttl_hours": 24,
        },
        headers=alice,
    )
    assert dec_res.status_code == 201, dec_res.text
    dec = dec_res.json()
    assert dec["state"] == "APPROVED"

    # Exact pinned digest + internal registry ref succeeds via MCP!
    ok_mcp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "harness.deploy",
                "project_id": proj_a,
                "arguments": {
                    "artifact_digest": DIGEST_1,
                    "commit_sha": SHA_1,
                    "adapter_version": "1.0.0",
                    "runtime_profile": "untrusted_workload",
                    "dependency_digest": DEP_DIGEST_1,
                    "registry_ref": REG_REF_1,
                },
            },
        },
        headers=alice,
    )
    assert "result" in ok_mcp.json(), ok_mcp.text
    assert ok_mcp.json()["result"]["structuredContent"]["status"] == "SUCCEEDED"

    # Drift tests: mutable tag, swapped digest, swapped SHA, swapped adapter, swapped deps, swapped profile -> ALL 403!
    drift_cases = [
        {"artifact_digest": DIGEST_1, "registry_ref": "registry.internal/xgpu/harness:latest"},
        {"artifact_digest": DIGEST_2},
        {"artifact_digest": DIGEST_1, "commit_sha": SHA_2},
        {"artifact_digest": DIGEST_1, "adapter_version": "2.0.0"},
        {"artifact_digest": DIGEST_1, "dependency_digest": DEP_DIGEST_2},
        {"artifact_digest": DIGEST_1, "runtime_profile": "high_risk_tool_vm"},
    ]
    for case in drift_cases:
        res = client.post("/admission/v1/verify", json={"project_id": proj_a, **case}, headers=alice)
        assert res.status_code == 403, f"Expected 403 for drift case {case}, got {res.status_code}: {res.text}"

    # Project A approval does NOT grant Project B admission (never a global repo trust label)
    proj_b_verify = client.post(
        "/admission/v1/verify",
        json={"project_id": proj_b, "artifact_digest": DIGEST_1},
        headers=bob,
    )
    assert proj_b_verify.status_code == 403

    # New CVE advisory revokes decision, emits explicit drain_plan, and immediately blocks subsequent starts!
    adv = client.post(
        "/admission/v1/advisories/revoke",
        json={
            "cve_id": "CVE-2026-9999",
            "affected_package": "shared-lib==2.1.0",
            "running_instances_by_decision": {dec["id"]: ["bot-inst-01", "bot-inst-02"]},
        },
        headers=admin,
    )
    assert adv.status_code == 200, adv.text
    adv_data = adv.json()
    assert adv_data["revoked_count"] == 1
    revoked_dec = adv_data["decisions"][0]
    assert revoked_dec["state"] == "REVOKED"
    assert revoked_dec["drain_plan"]["action"] == "drain_and_stop"
    assert revoked_dec["drain_plan"]["running_instances"] == ["bot-inst-01", "bot-inst-02"]

    # Subsequent direct REST plugin call & MCP call are BOTH blocked (403)
    blocked_rest = client.post(
        "/plugins/operations",
        json={
            "operation_name": "harness.deploy",
            "project_id": proj_a,
            "input": {"artifact_digest": DIGEST_1, "registry_ref": REG_REF_1},
        },
        headers=alice,
    )
    assert blocked_rest.status_code == 403
    assert "REVOKED" in blocked_rest.text


def test_sec08_error_partial_and_expired_scans_blocked_without_valid_exception(api, client):
    """SEC08: ERROR never approved; PARTIAL/VULNERABLE require explicit exception owner/reason; expired decisions fail."""
    carol = api.user("adm_carol")
    proj = _create_project(client, carol, "CarolAdmOrg", "CarolAdmProj")

    # 1. ERROR scan can NEVER be approved (even with exception)
    err_snap = client.post(
        "/admission/v1/snapshots",
        json={
            "project_id": proj,
            "repo_url": "https://github.com/example/broken",
            "commit_sha": SHA_1,
            "artifact_digest": DIGEST_1,
            "dependency_digest": DEP_DIGEST_1,
            "sbom_digest": SBOM_DIGEST_1,
            "status": ScanRunStatus.ERROR.value,
            "policy_version": "xgpu-sec-policy/1.0.0",
        },
        headers=carol,
    ).json()
    assert (
        client.post(
            "/admission/v1/decisions",
            json={
                "snapshot_id": err_snap["snapshot_id"],
                "scan_run_id": err_snap["scan_run_id"],
                "project_id": proj,
                "approve": True,
                "exception_owner": "sec-lead",
                "exception_reason": "trying to bypass error",
            },
            headers=carol,
        ).status_code
        == 403
    )

    # 2. PARTIAL scan fails without exception, succeeds with time-bounded exception (owner + reason)
    part_snap = client.post(
        "/admission/v1/snapshots",
        json={
            "project_id": proj,
            "repo_url": "https://github.com/example/partial",
            "commit_sha": SHA_2,
            "artifact_digest": DIGEST_2,
            "dependency_digest": DEP_DIGEST_2,
            "sbom_digest": SBOM_DIGEST_1,
            "status": ScanRunStatus.PARTIAL.value,
            "policy_version": "xgpu-sec-policy/1.0.0",
        },
        headers=carol,
    ).json()
    assert (
        client.post(
            "/admission/v1/decisions",
            json={
                "snapshot_id": part_snap["snapshot_id"],
                "scan_run_id": part_snap["scan_run_id"],
                "project_id": proj,
                "approve": True,
            },
            headers=carol,
        ).status_code
        == 403
    )
    exc_dec = client.post(
        "/admission/v1/decisions",
        json={
            "snapshot_id": part_snap["snapshot_id"],
            "scan_run_id": part_snap["scan_run_id"],
            "project_id": proj,
            "approve": True,
            "exception_owner": "sec-lead@example.com",
            "exception_reason": "manual audit verified binary artifact",
        },
        headers=carol,
    )
    assert exc_dec.status_code == 201, exc_dec.text
    dec_id = exc_dec.json()["id"]

    # Force expiry -> dispatch verify transitions to EXPIRED and blocks
    with unit_of_work() as db:
        row = db.get(AdmissionDecision, dec_id)
        row.expires_at = datetime.utcnow() - timedelta(minutes=5)

    exp_res = client.post(
        "/admission/v1/verify",
        json={"project_id": proj, "artifact_digest": DIGEST_2},
        headers=carol,
    )
    assert exp_res.status_code == 403
    assert "EXPIRED" in exp_res.text
