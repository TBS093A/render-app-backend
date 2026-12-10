"""Comprehensive test suite for the final 10 tickets (Wave B): S1 P2 (I01-I03) & F1 P2/P3 (B03, G02, R03-R05, S01, X02)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from xgpu.billing.reporting import FinOpsReportingService, FleetIdleRecord, UsageCostRecord
from xgpu.endpoints.runtimes import (
    EndpointRolloutController,
    RevisionState,
    format_embeddings_response,
    get_serving_runtime,
    stream_chat_completion_sse,
)
from xgpu.identity.sso import IdpClaims, SsoAuthError, SsoLifecycleService
from xgpu.scheduling.advanced import (
    FairshareBorrowingScheduler,
    GpuHardwareCaps,
    GpuSharingProfile,
    NodeTopology,
    PackingNode,
    PackingStrategy,
    QueuedTeamJob,
    TeamQueueConfig,
    TopologyRequirement,
    admit_gpu_sharing,
    fragmentation_ratio,
    select_packed_node,
    select_topology_gang,
)
from xgpu.workspaces.service import WorkspaceKind, WorkspaceManager, WorkspaceSecurityError, WorkspaceState


# ---------------------------------------------------------------------------
# I01, I02, I03 — Swappable Runtimes, OpenAI SSE Streaming & Canary Rollout
# ---------------------------------------------------------------------------


def test_i01_i02_i03_runtimes_sse_streaming_and_canary_rollback() -> None:
    # I01: vLLM continuous batching + tensor parallel reservation check; simple-transformers fallback
    vllm = get_serving_runtime("vllm")
    plan = vllm.validate_reservation(
        gpu_count=2, vram_mb_per_gpu=24576, model_weights_mb=32000, tensor_parallel_size=2
    )
    assert plan["continuous_batching"] is True and plan["tensor_parallel_size"] == 2
    simple = get_serving_runtime("simple-transformers")
    with pytest.raises(ValueError, match="tensor_parallel_size"):
        simple.validate_reservation(gpu_count=2, vram_mb_per_gpu=24576, model_weights_mb=4000, tensor_parallel_size=2)

    # I02: SSE yields first token immediately before full stream finishes & stops on disconnect
    disconnected = {"flag": False}
    gen = stream_chat_completion_sse(
        request_id="chatcmpl-1",
        model="llama-3",
        token_stream=["Hello", " ", "world", "!"],
        is_disconnected=lambda: disconnected["flag"],
    )
    first_chunk = next(gen)
    assert '"content": "Hello"' in first_chunk
    disconnected["flag"] = True
    assert list(gen) == []  # client disconnect cancelled generation immediately!

    emb = format_embeddings_response(model="bge-large", vectors=[[0.1, 0.2]], prompt_tokens=4)
    assert emb["object"] == "list" and emb["usage"]["total_tokens"] == 4

    # I03: Canary shift blocked until warmed-up ACTIVE; weighted routing & instant rollback
    rc = EndpointRolloutController()
    r1 = rc.create_revision(endpoint_id="ep-chat", model_version_id="mv-1", runtime_id="vllm")
    rc.mark_revision_ready(endpoint_id="ep-chat", revision_id=r1.revision_id, ready_replicas=2)
    assert r1.traffic_weight == 100

    r2 = rc.create_revision(endpoint_id="ep-chat", model_version_id="mv-2", runtime_id="sglang")
    with pytest.raises(RuntimeError, match="WARMING_UP"):
        rc.set_canary_weights(endpoint_id="ep-chat", weights_by_revision={r1.revision_id: 90, r2.revision_id: 10})

    rc.mark_revision_ready(endpoint_id="ep-chat", revision_id=r2.revision_id, ready_replicas=1)
    rc.set_canary_weights(endpoint_id="ep-chat", weights_by_revision={r1.revision_id: 80, r2.revision_id: 20})
    assert rc.route_request(endpoint_id="ep-chat", bucket_0_to_99=10).revision_id == r1.revision_id
    assert rc.route_request(endpoint_id="ep-chat", bucket_0_to_99=85).revision_id == r2.revision_id

    rc.rollback_to(endpoint_id="ep-chat", target_revision_id=r1.revision_id)
    assert r1.traffic_weight == 100 and r2.state == RevisionState.DRAINING


# ---------------------------------------------------------------------------
# B03 — FinOps Consumption Reporting & Chargeback CSV Export
# ---------------------------------------------------------------------------


def test_b03_finops_consumption_report_reconciles_ledger_and_exports_csv() -> None:
    svc = FinOpsReportingService()
    t0 = datetime(2026, 12, 10, 8, 0, 0)
    svc.add_usage(
        UsageCostRecord(
            "u1", 10, "hetzner-gpu", "gpu-rtx4090-1x", 4.0, Decimal("2.60"), Decimal("2.50"), t0,
            experiment_id="exp-1", model_version_id="mv-1",
        )
    )
    svc.add_usage(
        UsageCostRecord(
            "u2", 10, "aws-gpu", "gpu-h100-1x", 2.0, Decimal("6.00"), Decimal("6.20"), t0 + timedelta(hours=1),
            experiment_id="exp-1", model_version_id="mv-2",
        )
    )
    svc.add_idle(FleetIdleRecord("pool-1", "hetzner-gpu", "gpu-rtx4090-1x", 1.5, Decimal("0.98"), t0))

    rep = svc.project_report(project_id=10, start=t0 - timedelta(hours=1), end=t0 + timedelta(hours=2))
    assert rep["total_actual_cost_usd"] == "8.60"
    assert rep["total_gpu_hours"] == pytest.approx(6.0)
    assert rep["by_experiment_usd"]["exp-1"] == "8.60"
    assert rep["fleet_idle_cost_usd"] == "0.98"

    csv_text = svc.export_chargeback_csv(start=t0 - timedelta(hours=1), end=t0 + timedelta(hours=2))
    assert "record_id,project_id,provider,sku_id" in csv_text
    assert "hetzner-gpu" in csv_text and "aws-gpu" in csv_text


# ---------------------------------------------------------------------------
# G02 — OIDC SSO, Claim Mapping, MFA Gate & SCIM Deprovisioning
# ---------------------------------------------------------------------------


def test_g02_sso_oidc_mfa_and_scim_deprovisioning() -> None:
    class FakeIdp:
        def verify_id_token(self, raw_token: str) -> IdpClaims:
            if raw_token == "tok-no-mfa":
                return IdpClaims("sub-bob", "bob@co.io", ("ml-team",), amr_mfa_verified=False)
            return IdpClaims("sub-alice", "alice@co.io", ("ml-team",), amr_mfa_verified=True)

    sso = SsoLifecycleService(
        idp=FakeIdp(),
        group_to_project_role={"ml-team": (42, "MEMBER")},
        session_ttl_seconds=3600,
        require_mfa=True,
    )
    t0 = datetime(2026, 12, 10, 12, 0, 0)
    with pytest.raises(SsoAuthError, match="MFA"):
        sso.login_oidc("tok-no-mfa", now=t0)

    sess = sso.login_oidc("tok-alice", now=t0)
    assert sess.project_roles == {42: "MEMBER"}
    assert sso.validate_session(sess.session_id, project_id=42, now=t0 + timedelta(minutes=5)).subject == "sub-alice"

    # SCIM deprovisioning revokes existing active session immediately!
    res = sso.scim_deprovision_user("sub-alice")
    assert res["revoked_sessions"] == 1
    with pytest.raises(SsoAuthError):
        sso.validate_session(sess.session_id, project_id=42, now=t0 + timedelta(minutes=6))


# ---------------------------------------------------------------------------
# R03, R04, R05, S01 — GPU Sharing, Topology, Packing & Fairshare/Borrowing
# ---------------------------------------------------------------------------


def test_r03_r04_r05_s01_advanced_gpu_scheduling() -> None:
    # R03: MIG allowed on A100 with hardware memory isolation, rejected on RTX 4090
    a100 = GpuHardwareCaps("A100-80GB", 81920, supports_mig=True)
    rtx4090 = GpuHardwareCaps("RTX 4090", 24576, supports_mig=False)
    mig = admit_gpu_sharing(caps=a100, profile=GpuSharingProfile.MIG, requested_slices=1, total_slices=4)
    assert mig.hardware_memory_isolation is True and mig.billing_fraction == 0.25
    with pytest.raises(ValueError, match="MIG"):
        admit_gpu_sharing(caps=rtx4090, profile=GpuSharingProfile.MIG, requested_slices=1, total_slices=2)
    ts = admit_gpu_sharing(caps=rtx4090, profile=GpuSharingProfile.TIME_SHARING, requested_slices=1, total_slices=2)
    assert ts.hardware_memory_isolation is False and ts.billing_fraction == 0.5

    # R04: Gang never split across fabric domains or mismatched drivers
    nodes = [
        NodeTopology("n1", "ib-1", True, True, 2, "550.54", "12.4", free_gpus=8),
        NodeTopology("n2", "ib-2", True, True, 2, "550.54", "12.4", free_gpus=8),
        NodeTopology("n3", "ib-1", True, True, 2, "550.54", "12.4", free_gpus=8),
    ]
    gang = select_topology_gang(nodes, TopologyRequirement(nodes_needed=2, gpus_per_node=8, require_same_fabric=True))
    assert [n.node_id for n in gang] == ["n1", "n3"]

    # R05: BINPACK packs small 1-GPU job onto partially used node, preserving intact 8-GPU node
    pnodes = [
        PackingNode("full-8gpu", total_gpus=8, free_gpus=8, vram_mb_per_gpu=81920, reserved_for_large_gang=True),
        PackingNode("partial-2gpu", total_gpus=8, free_gpus=2, vram_mb_per_gpu=81920),
    ]
    chosen = select_packed_node(pnodes, gpus_requested=1, min_vram_mb=16384, strategy=PackingStrategy.BINPACK)
    assert chosen is not None and chosen.node_id == "partial-2gpu"
    assert fragmentation_ratio(pnodes, large_gang_size=8) == pytest.approx(0.2)

    # S01: Team B borrows idle GPUs when Team A is quiet; when Team A arrives, Team A reclaims its guaranteed share!
    fs = FairshareBorrowingScheduler(total_cluster_gpus=8)
    fs.register_team(TeamQueueConfig(project_id=1, guaranteed_gpus=4, weight=1.0))
    fs.register_team(TeamQueueConfig(project_id=2, guaranteed_gpus=4, weight=1.0))

    p1 = fs.schedule_pass([QueuedTeamJob("b1", 2, 4), QueuedTeamJob("b2", 2, 4)])
    assert p1["admitted"] == ["b1", "b2"] and p1["free_gpus"] == 0
    # Team A submits 4-GPU job within its guaranteed share -> reclaims Team B's borrowed job b2!
    p2 = fs.schedule_pass([QueuedTeamJob("a1", 1, 4)])
    assert p2["reclaimed"] == ["b2"] and p2["admitted"] == ["a1"]


# ---------------------------------------------------------------------------
# X02 — Interactive GPU Workspaces (Authenticated Proxy, Persistent Home & Idle Reclaim)
# ---------------------------------------------------------------------------


def test_x02_interactive_gpu_workspace_proxy_security_persistence_and_idle_reclaim() -> None:
    wm = WorkspaceManager()
    t0 = datetime(2026, 12, 10, 12, 0, 0)

    # Public unauthenticated port exposure is forbidden!
    with pytest.raises(WorkspaceSecurityError):
        wm.launch_workspace(
            project_id=1, owner_user_id=7, kind=WorkspaceKind.JUPYTER, expose_public_port=True, now=t0
        )

    ws = wm.launch_workspace(
        project_id=1, owner_user_id=7, kind=WorkspaceKind.VSCODE, gpu_count=1, idle_timeout_seconds=600, now=t0
    )
    # Wrong user or wrong token denied
    with pytest.raises(WorkspaceSecurityError):
        wm.access_via_proxy(workspace_id=ws.workspace_id, actor_user_id=99, proxy_token=ws.proxy_auth_token)
    with pytest.raises(WorkspaceSecurityError):
        wm.access_via_proxy(workspace_id=ws.workspace_id, actor_user_id=7, proxy_token="wrong-token")

    # Owner accesses via proxy and saves notebook to persistent home volume
    wm.access_via_proxy(workspace_id=ws.workspace_id, actor_user_id=7, proxy_token=ws.proxy_auth_token, now=t0)
    wm.save_file(workspace_id=ws.workspace_id, path="train.ipynb", content="print('hello gpu')")

    # Idle policy reclaims GPU after 600s inactivity
    reclaimed = wm.reclaim_idle(t0 + timedelta(seconds=650))
    assert reclaimed == [ws.workspace_id]
    assert ws.state == WorkspaceState.STOPPED_IDLE and ws.gpu_allocated is False

    # Reconnect restores GPU allocation and preserves all files on home volume!
    wm.reconnect(workspace_id=ws.workspace_id, owner_user_id=7, now=t0 + timedelta(seconds=700))
    assert ws.state == WorkspaceState.RUNNING and ws.gpu_allocated is True
    assert wm.read_file(workspace_id=ws.workspace_id, path="train.ipynb") == "print('hello gpu')"
