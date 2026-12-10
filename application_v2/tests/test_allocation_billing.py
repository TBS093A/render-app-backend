"""Tests for allocation-based billing, RateCards, PriceSnapshots & provider reconciliation (B01)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from xgpu.billing.models import AllocationUsage, PriceSnapshot
from xgpu.billing.pricing import RateCardCandidate, Rates, compute_slice_amounts, resolve_rate
from xgpu.db import SessionLocal


def test_rate_card_specificity_and_slice_amounts():
    fallback = Rates(gpu_hour=Decimal("1.0"), cpu_hour=Decimal("0.1"), provider_share=Decimal("0.8"))
    cards = [
        RateCardCandidate(
            id=1,
            version=1,
            pool_id=None,
            provider_user_id=None,
            gpu_sku="H100",
            user_gpu_hour=Decimal("4.0000"),
            user_cpu_hour=Decimal("0.1000"),
            provider_gpu_hour=Decimal("2.5000"),
            provider_cpu_hour=Decimal("0.0500"),
        ),
        RateCardCandidate(
            id=2,
            version=2,
            pool_id=10,
            provider_user_id=None,
            gpu_sku="H100",
            user_gpu_hour=Decimal("5.0000"),
            user_cpu_hour=Decimal("0.1000"),
            provider_gpu_hour=Decimal("3.0000"),
            provider_cpu_hour=Decimal("0.0500"),
        ),
    ]
    resolved = resolve_rate(cards, pool_id=10, provider_user_id=99, gpu_names=["NVIDIA H100 80GB"], fallback=fallback)
    assert resolved.rate_card_id == 2
    assert resolved.rate_card_version == 2

    user_charge, provider_cost, margin = compute_slice_amounts(
        resolved, gpu_task=True, allocated_gpus=1, seconds=3600
    )
    assert user_charge == Decimal("5.0000")
    assert provider_cost == Decimal("3.0000")
    assert margin == Decimal("2.0000")


def test_one_gpu_job_on_eight_gpu_host_pays_for_one_allocated_gpu_with_versioned_rate_card(api):
    admin = api.login("root", "root-password")
    alice = api.user("alice")
    bob = api.user("bob")

    # Admin creates v1 H100 RateCard: user pays 4.0/GPU-hr, provider cost is 2.5/GPU-hr (margin 1.5)
    rc1 = api.client.post(
        "/admin/billing/rate-cards",
        json={
            "name": "h100-standard",
            "gpu_sku": "H100",
            "user_gpu_hour": "4.0000",
            "provider_gpu_hour": "2.5000",
        },
        headers=admin,
    )
    assert rc1.status_code == 201, rc1.text
    assert rc1.json()["version"] == 1

    # Bob registers an 8-GPU H100 host
    eight_h100s = [
        {"index": i, "uuid": f"GPU-H100-HOST-{i}", "name": "NVIDIA H100 80GB", "memory": 80_000}
        for i in range(8)
    ]
    host = api.server(bob, shared=True, tasks_limit=8, gpus=eight_h100s, capabilities=["blender-render"])

    # Alice submits a 1-GPU render job
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=1)
    assert api.schedule().assigned == 1
    (assignment,) = api.heartbeat(host)["assignments"]
    attempt_id = assignment["attempt_id"]
    assert len(assignment["allocation"]["gpu_uuids"]) == 1  # only 1 of 8 GPUs reserved!
    api.event(host, attempt_id, status="RUNNING")

    # Simulate healthy heartbeats keeping the lease active across a 2-hour run
    t1 = datetime.utcnow() + timedelta(hours=1)
    t2 = t1 + timedelta(hours=1)
    with SessionLocal() as session:
        from xgpu.jobs.models import Attempt

        att = session.get(Attempt, attempt_id)
        att.lease_expires_at = t2 + timedelta(minutes=10)
        session.commit()

    # Meter after 1 hour: alice pays 4.0 (1 GPU, NOT 8*4=32!), bob earns 2.5 (provider_cost), margin 1.5
    api.schedule(t1)
    # Replaying reconciler at same timestamp must NEVER double-bill!
    api.schedule(t1)

    alice_bal = Decimal(api.client.get("/credits", headers=alice).json()["balance"])
    bob_bal = Decimal(api.client.get("/credits", headers=bob).json()["balance"])
    assert alice_bal == pytest.approx(Decimal("-4.0000"), abs=Decimal("0.02"))
    assert bob_bal == pytest.approx(Decimal("2.5000"), abs=Decimal("0.02"))

    usage_resp = api.client.get(f"/billing/usage?job_id={job['id']}", headers=alice)
    assert usage_resp.status_code == 200, usage_resp.text
    body = usage_resp.json()
    assert len(body["items"]) == 1
    row = body["items"][0]
    assert row["allocated_gpus"] == 1
    assert Decimal(row["user_charge"]) == pytest.approx(Decimal("4.0000"), abs=Decimal("0.02"))
    assert Decimal(row["provider_cost"]) == pytest.approx(Decimal("2.5000"), abs=Decimal("0.02"))
    assert Decimal(row["platform_margin"]) == pytest.approx(Decimal("1.5000"), abs=Decimal("0.02"))

    # Admin publishes v2 RateCard (8.0/hr) while attempt is still running -> PriceSnapshot locks v1!
    rc2 = api.client.post(
        "/admin/billing/rate-cards",
        json={
            "name": "h100-standard",
            "gpu_sku": "H100",
            "user_gpu_hour": "8.0000",
            "provider_gpu_hour": "5.0000",
        },
        headers=admin,
    )
    assert rc2.status_code == 201 and rc2.json()["version"] == 2

    t2 = t1 + timedelta(hours=1)
    api.schedule(t2)
    alice_bal_2 = Decimal(api.client.get("/credits", headers=alice).json()["balance"])
    # Second hour STILL billed at snapshot v1 (4.0/hr -> total -8.0, not -12.0!)
    assert alice_bal_2 == pytest.approx(Decimal("-8.0000"), abs=Decimal("0.03"))

    with SessionLocal() as session:
        snaps = session.query(PriceSnapshot).filter(PriceSnapshot.attempt_id == attempt_id).all()
        assert len(snaps) == 1 and snaps[0].rate_card_version == 1
        slices = session.query(AllocationUsage).filter(AllocationUsage.attempt_id == attempt_id).all()
        assert len(slices) == 2
