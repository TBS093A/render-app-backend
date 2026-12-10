"""Tests for T01: attempt-scoped transfer credential refresh and lease/ownership fencing."""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from xgpu.db import SessionLocal
from xgpu.jobs.models import Attempt
from xgpu.storage.base import FakeStorage


class ExpiringFakeStorage(FakeStorage):
    """FakeStorage issuing presigned URLs/policies with explicit expiry timestamps against a test clock."""

    def __init__(self, clock, ttl_seconds: int = 300) -> None:
        super().__init__()
        self._clock = clock
        self._ttl = ttl_seconds
        self._seq = 0

    def _expires_at(self) -> int:
        self._seq += 1
        return int(self._clock() + self._ttl)

    def presign_get(self, key: str) -> str:
        return f"{self.base_url}/{self.bucket}/{key}?exp={self._expires_at()}&seq={self._seq}"

    def presign_put(self, key: str) -> str:
        return f"{self.base_url}/{self.bucket}/{key}?exp={self._expires_at()}&seq={self._seq}&method=PUT"

    def presign_post(self, prefix: str) -> dict:
        exp = self._expires_at()
        return {
            "url": f"{self.base_url}/{self.bucket}",
            "fields": {"key": prefix + "${filename}", "policy": f"exp={exp}&seq={self._seq}", "x-exp": str(exp)},
        }

    def upload_with_policy(self, policy_target: dict, key: str, data: bytes) -> None:
        exp = int(policy_target["fields"]["x-exp"])
        if self._clock() > exp:
            raise PermissionError("403 Request has expired")
        self.put(key, data)

    def put_with_url(self, url: str, key: str, data: bytes) -> None:
        exp = int(parse_qs(urlparse(url).query)["exp"][0])
        if self._clock() > exp:
            raise PermissionError("403 Request has expired")
        self.put(key, data)


def test_expired_upload_policy_refreshes_and_completes_without_data_loss(client, bus):
    from conftest import Api

    clock = [1000.0]
    expiring_storage = ExpiringFakeStorage(clock=lambda: clock[0], ttl_seconds=60)
    client.app.state.storage = expiring_storage
    api = Api(client, bus, expiring_storage)

    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=1)

    assert api.schedule().assigned == 1
    (assignment,) = api.heartbeat(node)["assignments"]
    attempt_id = assignment["attempt_id"]
    assert assignment["presign_expires_in_seconds"] > 0
    api.event(node, attempt_id, status="RUNNING")

    # Advance test clock past presigned TTL while the attempt lease is still kept alive by heartbeat
    clock[0] += 120.0
    api.heartbeat(node, running=[attempt_id])

    output_key = assignment["outputs"]["prefix"] + "frame_0001.png"
    with pytest.raises(PermissionError, match="403 Request has expired"):
        expiring_storage.upload_with_policy(assignment["outputs"]["upload"], output_key, b"png-bytes")

    # Agent refreshes transfer credentials scoped to this active attempt
    refresh = client.post(f"/agent/v1/attempts/{attempt_id}/transfer-refresh", headers=node["agent"])
    assert refresh.status_code == 200, refresh.text
    creds = refresh.json()
    assert creds["attempt_id"] == attempt_id
    assert creds["expires_in_seconds"] > 0
    assert creds["outputs"]["prefix"] == assignment["outputs"]["prefix"]
    assert creds["outputs"]["upload"] != assignment["outputs"]["upload"]
    assert creds["log"]["upload"] != assignment["log"]["upload"]

    # Retry upload with refreshed policy and log URL -> succeeds without data loss!
    expiring_storage.upload_with_policy(creds["outputs"]["upload"], output_key, b"png-bytes")
    expiring_storage.put_with_url(creds["log"]["upload"], f"logs/{attempt_id}.log", b"done")
    api.event(node, attempt_id, status="SUCCEEDED")

    assert api.job(alice, job["id"])["status"] == "SUCCEEDED"
    assert expiring_storage.read(output_key, 1024) == b"png-bytes"


def test_transfer_refresh_forbidden_for_foreign_node_expired_lease_or_terminal_attempt(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    node_a = api.server(alice, name="node-a")
    node_b = api.server(bob, name="node-b")
    api.render_job(alice, model["id"], frame_start=1, frame_end=1)

    assert api.schedule().assigned == 1
    (assignment,) = api.heartbeat(node_a)["assignments"]
    attempt_id = assignment["attempt_id"]

    # Foreign node cannot refresh node_a's attempt
    foreign = api.client.post(f"/agent/v1/attempts/{attempt_id}/transfer-refresh", headers=node_b["agent"])
    assert foreign.status_code == 404

    # Expired lease (even before reconciler marks LOST) is rejected with 409
    db = SessionLocal()
    try:
        attempt = db.get(Attempt, attempt_id)
        attempt.lease_expires_at = datetime.utcnow() - timedelta(seconds=5)
        db.commit()
    finally:
        db.close()

    expired = api.client.post(f"/agent/v1/attempts/{attempt_id}/transfer-refresh", headers=node_a["agent"])
    assert expired.status_code == 409
    assert "expired" in expired.json()["detail"].lower()

    # Renew lease via heartbeat, then complete attempt -> terminal attempt refresh is rejected with 409
    api.heartbeat(node_a, running=[attempt_id])
    api.event(node_a, attempt_id, status="SUCCEEDED")
    terminal = api.client.post(f"/agent/v1/attempts/{attempt_id}/transfer-refresh", headers=node_a["agent"])
    assert terminal.status_code == 409
