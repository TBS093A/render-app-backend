"""Credits: usage metered into a ledger, earnings for node owners, placement gated by balance."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from xgpu import config
from xgpu.billing.pricing import Rates, charge, earning

RATES = Rates(gpu_hour=Decimal("1.0"), cpu_hour=Decimal("0.1"), provider_share=Decimal("0.8"))


@pytest.fixture
def billing(monkeypatch):
    """XGPU_BILLING on (the default is off)."""
    settings = replace(config.get_settings(), billing=True)
    for module in ("xgpu.billing.service", "xgpu.billing.api", "xgpu.scheduling.reconciler"):
        monkeypatch.setattr(f"{module}.get_settings", lambda: settings)
    return settings


def credits(api, headers) -> dict:
    return api.client.get("/credits", headers=headers).json()


def entries(api, headers) -> list[dict]:
    return api.client.get("/credits/entries", headers=headers).json()["items"]


def grant(api, user_id: int, amount: str):
    root = api.login("root", "root-password")
    return api.client.post(f"/admin/users/{user_id}/credits", json={"amount": amount}, headers=root)


def user_id(api, headers) -> int:
    return api.client.get("/users/me", headers=headers).json()["id"]


def submit(api, headers):
    return api.render_job(headers, api.blend_model(headers)["id"], frame_start=1, frame_end=1)


def test_prices():
    assert RATES.hourly(gpu_task=True, node_gpus=4) == Decimal("4.0")
    assert RATES.hourly(gpu_task=True, node_gpus=0) == Decimal("1.0")  # at least one GPU
    assert RATES.hourly(gpu_task=False, node_gpus=4) == Decimal("0.1")
    assert charge(Decimal("4.0"), 1800) == Decimal("2.0000")
    assert earning(Decimal("2.0"), RATES) == Decimal("1.6000")


def test_time_on_another_users_node_is_paid_and_earned(api):
    alice, bob = api.user("alice"), api.user("bob")
    submit(api, alice)
    node = api.server(bob, shared=True)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="RUNNING")

    later = datetime.utcnow() + timedelta(hours=2)
    api.schedule(later)  # still running: two hours billed so far
    assert Decimal(credits(api, alice)["balance"]) == pytest.approx(Decimal("-2.0"), abs=Decimal("0.01"))
    assert Decimal(credits(api, bob)["balance"]) == pytest.approx(Decimal("1.6"), abs=Decimal("0.01"))
    (usage,) = entries(api, alice)
    assert usage["kind"] == "USAGE" and usage["server_id"] == node["id"] and usage["seconds"] >= 7200
    api.schedule(later)  # the same time is never billed twice
    assert len(entries(api, alice)) == 1 and len(entries(api, bob)) == 1


def test_time_on_ones_own_node_is_free(api):
    alice = api.user("alice")
    submit(api, alice)
    node = api.server(alice)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="RUNNING")
    api.schedule(datetime.utcnow() + timedelta(hours=5))
    assert entries(api, alice) == [] and Decimal(credits(api, alice)["balance"]) == 0


def test_without_credits_only_ones_own_nodes_take_the_work(api, billing):
    alice, bob = api.user("alice"), api.user("bob")
    submit(api, alice)
    shared = api.server(bob, shared=True)
    api.schedule()
    assert api.heartbeat(shared)["assignments"] == []
    assert credits(api, alice) | {"balance": None} == {"balance": None, "billing": True, "may_use_other_nodes": False}

    assert grant(api, user_id(api, alice), "10").status_code == 201
    api.schedule()
    assert len(api.heartbeat(shared)["assignments"]) == 1


def test_out_of_credits_still_runs_on_ones_own_node(api, billing):
    alice = api.user("alice")
    submit(api, alice)
    own = api.server(alice)
    api.schedule()
    assert len(api.heartbeat(own)["assignments"]) == 1


def test_only_admins_grant_and_zero_is_refused(api):
    alice = api.user("alice")
    alice_id = user_id(api, alice)
    response = api.client.post(f"/admin/users/{alice_id}/credits", json={"amount": "5"}, headers=alice)
    assert response.status_code == 403
    assert grant(api, alice_id, "0").status_code == 422
    assert grant(api, 999_999, "5").status_code == 404
    assert grant(api, alice_id, "5").json()["kind"] == "GRANT"
    assert grant(api, alice_id, "-2").json()["kind"] == "ADJUSTMENT"
    assert Decimal(credits(api, alice)["balance"]) == Decimal("3")


def test_sign_up_credits(api, monkeypatch):
    settings = replace(config.get_settings(), signup_credits=25.0)
    monkeypatch.setattr("xgpu.billing.service.get_settings", lambda: settings)
    alice = api.user("alice")
    (gift,) = entries(api, alice)
    assert (gift["kind"], Decimal(gift["amount"])) == ("GRANT", Decimal("25"))


def test_the_price_list_is_public_to_users(api):
    prices = api.client.get("/credits/prices", headers=api.user("alice")).json()
    assert Decimal(prices["provider_share"]) == Decimal("0.8")
