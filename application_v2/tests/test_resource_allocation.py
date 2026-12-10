"""Tests for R01 (declarative CPU/RAM/GPU requests) and R02 (atomic per-device UUID leases & fencing)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from xgpu.db import SessionLocal
from xgpu.jobs.models import Attempt, DeviceLease
from xgpu.scheduling.placement import Candidate, eligible, place_group
from xgpu.scheduling.resources import GPUDevice, ResourceCapacity, ResourceRequest


def _submit_ddp(api, headers, code_dataset_id: int, **extra) -> dict:
    params = {"code_dataset_id": code_dataset_id, "entrypoint": "train.py", "nodes": 1, **extra}
    resp = api.client.post("/jobs", json={"workload_type": "pytorch-ddp", "params": params}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _submit_batch(api, headers, **extra) -> dict:
    params = {"image": "xgpu-inference:3", "command": ["python", "-c", "print(1)"], **extra}
    resp = api.client.post("/jobs", json={"workload_type": "container-batch", "params": params}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


# --- R01: pure ResourceRequest / ResourceCapacity & hard vs preference separation ----------------


def test_resource_request_invariants_and_hard_vs_preference():
    assert ResourceRequest(gpu=False).effective_gpu_count == 0
    assert ResourceRequest(gpu=True).effective_gpu_count == 1
    assert ResourceRequest(gpu_count=0).gpu is False
    assert ResourceRequest(gpu=False, gpu_count=2).gpu is True

    with pytest.raises(ValueError):
        ResourceRequest(gpu_count=-1)
    with pytest.raises(ValueError):
        ResourceRequest(cpu_cores=-2)
    with pytest.raises(ValueError):
        ResourceRequest(ram_mb=-128)

    rtx = Candidate(
        server_id=1,
        owner_id=10,
        site="s",
        is_shared=True,
        capabilities=frozenset({"pytorch-ddp"}),
        free_slots=4,
        active=0,
        gpu_memory_mb=24_000,
        capacity=ResourceCapacity(
            total_cpu_cores=32,
            free_cpu_cores=32,
            total_ram_mb=131_072,
            free_ram_mb=131_072,
            gpus=(GPUDevice("GPU-rtx-0", 0, "NVIDIA RTX 4090", 24_000),),
            free_gpus=(GPUDevice("GPU-rtx-0", 0, "NVIDIA RTX 4090", 24_000),),
        ),
    )
    h100 = Candidate(
        server_id=2,
        owner_id=10,
        site="s",
        is_shared=True,
        capabilities=frozenset({"pytorch-ddp"}),
        free_slots=4,
        active=0,
        gpu_memory_mb=80_000,
        capacity=ResourceCapacity(
            total_cpu_cores=64,
            free_cpu_cores=64,
            total_ram_mb=262_144,
            free_ram_mb=262_144,
            gpus=(GPUDevice("GPU-h100-0", 0, "NVIDIA H100 80GB", 80_000),),
            free_gpus=(GPUDevice("GPU-h100-0", 0, "NVIDIA H100 80GB", 80_000),),
        ),
    )

    # Hard model filter rejects RTX
    hard_h100 = ResourceRequest(gpu_count=1, accelerator_models=("H100",))
    assert not eligible(rtx, user_id=10, workload="pytorch-ddp", req=hard_h100)
    assert eligible(h100, user_id=10, workload="pytorch-ddp", req=hard_h100)

    # Soft preference selects H100 when available, but still allows RTX when alone
    prefer_h100 = ResourceRequest(gpu_count=1, preferred_accelerator_models=("H100",))
    assert place_group([rtx, h100], size=1, user_id=10, workload="pytorch-ddp", req=prefer_h100)[0].server_id == 2
    assert place_group([rtx], size=1, user_id=10, workload="pytorch-ddp", req=prefer_h100)[0].server_id == 1


# --- R01: end-to-end 8-GPU DDP rejected on 1-GPU node & full vector admission --------------------


def test_ddp_8_gpu_stays_pending_on_1_gpu_node_and_runs_on_8_gpu_node(api):
    alice = api.user("alice")
    code_id = api.dataset(alice, {"train.py": b"print('ok')"})["id"]
    small_node = api.server(alice, name="1gpu", capabilities=("pytorch-ddp",), gpu_count=1, tasks_limit=1)

    job = _submit_ddp(api, alice, code_id, gpus_per_node=8)
    report = api.schedule()
    assert report.assigned == 0
    assert api.job(alice, job["id"])["status"] == "PENDING"
    assert api.heartbeat(small_node)["assignments"] == []

    big_node = api.server(alice, name="8gpu", capabilities=("pytorch-ddp",), gpu_count=8, tasks_limit=1)
    report = api.schedule()
    assert report.assigned == 1
    (assignment,) = api.heartbeat(big_node)["assignments"]
    assert assignment["requirements"]["gpu_count"] == 8
    assert len(assignment["allocation"]["gpu_uuids"]) == 8
    assert len(set(assignment["allocation"]["gpu_uuids"])) == 8


def test_full_vector_2gpu_16cpu_64gib_requires_entire_vector(api):
    alice = api.user("alice")
    # Has 2 GPUs, but only 8 CPUs and 32 GiB RAM -> must NOT run a 2-GPU / 16-CPU / 64-GiB job
    underpowered = api.server(
        alice,
        name="small-cpu-ram",
        capabilities=("container-batch",),
        gpu_count=2,
        tasks_limit=2,
        cpu_cores=8,
        ram="32GB",
    )
    job = _submit_batch(api, alice, gpu_count=2, cpu_cores=16, ram_mb=65_536)

    assert api.schedule().assigned == 0
    assert api.heartbeat(underpowered)["assignments"] == []

    # Adequate node with 2 GPUs, 16 CPUs, 64 GiB RAM takes the job
    full_node = api.server(
        alice,
        name="full-vector",
        capabilities=("container-batch",),
        gpu_count=2,
        tasks_limit=2,
        cpu_cores=16,
        ram="64GB",
    )
    assert api.schedule().assigned == 1
    (assignment,) = api.heartbeat(full_node)["assignments"]
    assert assignment["allocation"]["cpu_cores"] == 16.0
    assert assignment["allocation"]["ram_mb"] == 65_536
    assert len(assignment["allocation"]["gpu_uuids"]) == 2


# --- R02: disjoint GPU UUID allocation, DB fencing, and late-report protection -------------------


def test_four_gpu_host_assigns_disjoint_uuids_to_two_2gpu_jobs_and_blocks_third(api):
    alice = api.user("alice")
    gpus = [
        {"index": i, "uuid": f"GPU-aaaa-000{i}", "name": "NVIDIA A100", "memory": 40_000}
        for i in range(4)
    ]
    host = api.server(
        alice,
        name="host-4gpu",
        capabilities=("container-batch",),
        tasks_limit=4,
        gpus=gpus,
        cpu_cores=32,
        ram="128GB",
    )

    _submit_batch(api, alice, gpu_count=2, cpu_cores=8, ram_mb=32_768)
    _submit_batch(api, alice, gpu_count=2, cpu_cores=8, ram_mb=32_768)
    job3 = _submit_batch(api, alice, gpu_count=2, cpu_cores=8, ram_mb=32_768)

    report = api.schedule()
    assert report.assigned == 2  # 4 GPUs full; 3rd job stays PENDING
    assignments = api.heartbeat(host)["assignments"]
    assert len(assignments) == 2

    uuids_a = set(assignments[0]["allocation"]["gpu_uuids"])
    uuids_b = set(assignments[1]["allocation"]["gpu_uuids"])
    assert len(uuids_a) == 2 and len(uuids_b) == 2
    assert uuids_a.isdisjoint(uuids_b)
    assert uuids_a | uuids_b == {g["uuid"] for g in gpus}
    assert api.job(alice, job3["id"])["status"] == "PENDING"

    # Once job 1 succeeds, its 2 GPU leases are released and job 3 acquires them
    api.event(host, assignments[0]["attempt_id"], status="SUCCEEDED")
    assert api.schedule().assigned == 1
    (assignment3,) = api.heartbeat(host, running=[assignments[1]["attempt_id"]])["assignments"]
    assert set(assignment3["allocation"]["gpu_uuids"]) == uuids_a


def test_postgres_partial_unique_index_prevents_parallel_double_allocation(api):
    alice = api.user("alice")
    host = api.server(
        alice,
        name="fenced-host",
        capabilities=("container-batch",),
        tasks_limit=2,
        gpus=[{"index": 0, "uuid": "GPU-fenced-0", "name": "RTX 4090", "memory": 24_000}],
    )
    _submit_batch(api, alice, gpu_count=1)
    assert api.schedule().assigned == 1

    db = SessionLocal()
    try:
        attempt = db.query(Attempt).first()
        assert attempt is not None
        # Attempt to insert a second active DeviceLease for the exact same (server_id, device_uuid)
        # simulating a concurrent scheduler bypassing the advisory lock -> DB enforces atomicity!
        dup = DeviceLease(
            attempt_id=attempt.id,
            server_id=host["id"],
            device_uuid="GPU-fenced-0",
            active=True,
            leased_at=datetime.utcnow(),
        )
        db.add(dup)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    finally:
        db.close()


def test_lost_lease_and_late_report_cannot_release_another_attempts_gpu_lease(api):
    alice = api.user("alice")
    host = api.server(
        alice,
        name="single-gpu",
        capabilities=("container-batch",),
        tasks_limit=2,
        gpus=[{"index": 0, "uuid": "GPU-sole-0", "name": "RTX 4090", "memory": 24_000}],
    )
    _submit_batch(api, alice, gpu_count=1)
    assert api.schedule().assigned == 1
    (first_assignment,) = api.heartbeat(host)["assignments"]
    first_id = first_assignment["attempt_id"]
    assert first_assignment["allocation"]["gpu_uuids"] == ["GPU-sole-0"]

    # Expire attempt 1's lease -> LOST releases GPU-sole-0, scheduler immediately reassigns to attempt 2
    later = datetime.utcnow() + timedelta(seconds=120)
    # Refresh server heartbeat so node stays ONLINE while attempt 1's lease expires
    api.heartbeat(host, running=[])
    report = api.schedule(later)
    assert report.lost == 1
    # Re-heartbeat so node is online at `later` and scheduler assigns attempt 2
    db = SessionLocal()
    try:
        from xgpu.compute.models import Server, ServerStatus

        srv = db.get(Server, host["id"])
        srv.status = ServerStatus.ONLINE
        srv.last_heartbeat_at = later
        db.commit()
    finally:
        db.close()

    report2 = api.schedule(later)
    assert report2.assigned == 1
    (second_assignment,) = api.heartbeat(host)["assignments"]
    second_id = second_assignment["attempt_id"]
    assert second_id != first_id
    assert second_assignment["allocation"]["gpu_uuids"] == ["GPU-sole-0"]

    # Late report arrives from the old agent for attempt 1 -> must be rejected and MUST NOT touch attempt 2's lease!
    late = api.event(host, first_id, status="SUCCEEDED")
    assert late["accepted"] is False
    assert late["stop"] is True

    db = SessionLocal()
    try:
        active_leases = db.query(DeviceLease).filter(DeviceLease.active.is_(True)).all()
        assert len(active_leases) == 1
        assert active_leases[0].attempt_id == second_id
        assert active_leases[0].device_uuid == "GPU-sole-0"
    finally:
        db.close()
