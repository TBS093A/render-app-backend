import pytest
from starlette.websockets import WebSocketDisconnect


def test_job_events_stream_until_the_job_finishes(api):
    alice = api.user("alice")
    token = alice["Authorization"].split()[1]
    model = api.blend_model(alice)
    node = api.server(alice)
    job = api.render_job(alice, model["id"])
    api.relay()  # job.created is published before anyone listens

    with api.client.websocket_connect(f"/jobs/{job['id']}/events?token={token}") as ws:
        snapshot = ws.receive_json()
        assert snapshot["type"] == "job.snapshot" and snapshot["job"]["status"] == "PENDING"

        api.schedule()
        attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]
        api.event(node, attempt_id, status="RUNNING", progress=0.25, log_lines=["Fra:1 Mem:100M"])
        api.event(node, attempt_id, status="SUCCEEDED")
        api.relay()

        received = []
        while True:
            event = ws.receive_json()
            received.append(event["type"])
            if event["type"] == "job.succeeded":
                break
        assert received[:2] == ["task.assigned", "job.running"]
        assert "task.progress" in received and received[-1] == "job.succeeded"


def test_job_events_reject_bad_token_and_strangers(api):
    alice = api.user("alice")
    bob = api.user("bob")
    job = api.render_job(alice, api.blend_model(alice)["id"])
    with pytest.raises(WebSocketDisconnect):
        with api.client.websocket_connect(f"/jobs/{job['id']}/events?token=nope") as ws:
            ws.receive_json()
    bob_token = bob["Authorization"].split()[1]
    with pytest.raises(WebSocketDisconnect):
        with api.client.websocket_connect(f"/jobs/{job['id']}/events?token={bob_token}") as ws:
            ws.receive_json()
