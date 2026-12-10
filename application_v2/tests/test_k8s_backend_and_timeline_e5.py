"""Tests for Stage E5: Z01 (Kubernetes ExecutionBackend) and OBS03 (K8s Events & Correlated Error Timeline)."""

from __future__ import annotations

import pytest

from xgpu.execution import (
    DeclarativeJobSpec,
    DeviceAuthorityConflictError,
    DockerAgentExecutionAdapter,
    ExecutionState,
    KubernetesConnectorExecutionAdapter,
    PoolBackendRegistry,
)


def _create_project(client, headers: dict, org_name: str, proj_name: str) -> int:
    org = client.post("/organizations", json={"name": org_name, "slug": org_name.lower()}, headers=headers).json()
    proj = client.post(
        f"/organizations/{org['id']}/projects",
        json={"name": proj_name, "slug": proj_name.lower()},
        headers=headers,
    ).json()
    return proj["id"]


def test_z01_declarative_job_runs_on_docker_and_k8s_without_gpu_double_scheduling():
    """Z01: Same job contract runs on Docker and K8s pools; connector restart is idempotent; GPU authority never overlaps."""
    docker_adapter = DockerAgentExecutionAdapter(default_node="docker-gpu-1")
    k8s_adapter = KubernetesConnectorExecutionAdapter(cluster_uid="cls-lab-1", namespace="ml-jobs")

    registry = PoolBackendRegistry()
    registry.bind_pool("docker-pool", docker_adapter, node_ids=("node-docker-1",))
    registry.bind_pool("k8s-pool", k8s_adapter, node_ids=("node-k8s-1",))

    # Docker agent CANNOT claim authority over a node already owned by K8s (prevents GPU double-scheduling!)
    with pytest.raises(DeviceAuthorityConflictError):
        registry.bind_pool("conflict-pool", docker_adapter, node_ids=("node-k8s-1",))

    # Same declarative contract runs on Docker pool
    docker_spec = DeclarativeJobSpec(
        job_id="job-docker-01",
        project_id=1,
        pool_name="docker-pool",
        dispatch_key="dk-docker-1",
        workload_type="lora-finetune",
        image="xgpu/trainer@sha256:" + "a" * 64,
        gpu_count=1,
    )
    dh, d_created = registry.submit_declarative(docker_spec)
    assert d_created is True
    assert dh.device_scheduler == "xgpu_device_lease"
    assert dh.state == ExecutionState.RUNNING

    # Same declarative contract runs on K8s pool delegating GPUs to Kubernetes
    k8s_spec = DeclarativeJobSpec(
        job_id="job-k8s-01",
        project_id=1,
        pool_name="k8s-pool",
        dispatch_key="dk-k8s-1",
        workload_type="lora-finetune",
        image="xgpu/trainer@sha256:" + "a" * 64,
        gpu_count=2,
    )
    kh1, k_created1 = registry.submit_declarative(k8s_spec)
    assert k_created1 is True
    assert kh1.device_scheduler == "kubernetes"
    assert kh1.pod_name is not None

    # Connector restart + duplicate submit does NOT duplicate K8s Job/Pod
    k8s_adapter.simulate_connector_restart()
    kh2, k_created2 = registry.submit_declarative(k8s_spec)
    assert k_created2 is False
    assert kh2.pod_name == kh1.pod_name

    # Status reconciliation & cancel work cleanly
    k8s_adapter.mark_pod_status("dk-k8s-1", ExecutionState.RUNNING)
    assert k8s_adapter.reconcile_status("dk-k8s-1").state == ExecutionState.RUNNING
    assert k8s_adapter.cancel("dk-k8s-1").state == ExecutionState.CANCELED
    assert len(k8s_adapter.fetch_logs("dk-k8s-1")) >= 2


def test_obs03_k8s_event_leader_dedup_and_correlated_error_timeline(api, client):
    """OBS03: Collector restart never duplicates K8s events; timeline separates streams and links host, pod, logs & trace."""
    alice = api.user("obs03_alice")
    proj_id = _create_project(client, alice, "Obs3Org", "Obs3Proj")

    event_payload = {
        "cluster_uid": "cls-lab-1",
        "event_uid": "evt-oom-001",
        "resource_version": "4421",
        "count": 1,
        "project_id": proj_id,
        "namespace": "ml-jobs",
        "involved_kind": "Pod",
        "involved_name": "xgpu-job-1-pod",
        "reason": "OOMKilled",
        "message": "Container trainer exceeded memory limit",
        "event_type": "Warning",
        "node_name": "k8s-gpu-worker-0",
        "job_id": "job-oom-1",
        "attempt_id": 77,
        "operation_id": "op-oom-1",
        "trace_id": "trace-oom-1",
    }

    # First ingest from leader succeeds
    r1 = client.post("/telemetry/v1/ingest/k8s-events", json=event_payload, headers=alice)
    assert r1.status_code == 201, r1.text
    assert r1.json()["accepted"] is True

    # Replayed event after collector restart is deduplicated (accepted=False)
    r2 = client.post("/telemetry/v1/ingest/k8s-events", json=event_payload, headers=alice)
    assert r2.status_code == 201
    assert r2.json()["accepted"] is False

    # Non-leader standby collector is ignored
    r3 = client.post(
        "/telemetry/v1/ingest/k8s-events",
        json={**event_payload, "event_uid": "evt-standby", "collector_id": "standby-follower-1"},
        headers=alice,
    )
    assert r3.json()["accepted"] is False

    # Ingest correlated multiline traceback log (WITHOUT trace span yet -> trace must stay empty, never fabricated from stdout!)
    client.post(
        "/telemetry/v1/ingest/logs",
        json={
            "project_id": proj_id,
            "source": "k8s-pod/xgpu-job-1-pod",
            "level": "ERROR",
            "message": "Traceback (most recent call last):\n  File 'run.py'\nMemoryError: CUDA OOM",
            "trace_id": "trace-oom-1",
            "operation_id": "op-oom-1",
            "job_id": "job-oom-1",
            "attempt_id": 77,
        },
        headers=alice,
    )

    # Query correlated error timeline -> verifies distinct streams, explicit cloud_audit_status, and zero fabricated trace
    tl = client.get(
        "/telemetry/v1/timeline",
        params={"project_id": proj_id, "job_id": "job-oom-1", "trace_id": "trace-oom-1", "operation_id": "op-oom-1"},
        headers=alice,
    )
    assert tl.status_code == 200, tl.text
    data = tl.json()
    assert len(data["streams"]["k8s_events"]) == 1  # strictly deduplicated
    assert data["streams"]["k8s_events"][0]["involved_name"] == "xgpu-job-1-pod"
    assert data["streams"]["k8s_events"][0]["node_name"] == "k8s-gpu-worker-0"
    assert isinstance(data["streams"]["api_audit"], list)
    assert isinstance(data["streams"]["domain_events"], list)
    assert data["cloud_audit_status"] == "unavailable"
    assert len(data["logs"]) == 1
    assert "MemoryError: CUDA OOM" in data["logs"][0]["message"]
    assert data["trace"]["spans"] == []  # never fabricated from stdout
    assert data["trace"]["instrumented"] is False
