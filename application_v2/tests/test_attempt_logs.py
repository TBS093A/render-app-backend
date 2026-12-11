"""Full attempt logs live in object storage; the database keeps only their tail."""


def test_full_log_is_uploaded_by_the_node_and_linked_for_readers(api):
    alice = api.user("alice")
    bob = api.user("bob")
    node = api.server(alice)
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=2, frames_per_task=2)
    api.schedule()
    assignment = api.heartbeat(node)["assignments"][0]
    attempt_id = assignment["attempt_id"]
    key = f"{api.user_id(alice)}/logs/{job['id']}/{attempt_id}.log"
    assert assignment["log"] == {"upload": f"http://storage.invalid/xgpu/{key}?signature=fake&method=PUT"}

    path = f"/jobs/{job['id']}/attempts/{attempt_id}/log"
    api.event(node, attempt_id, status="RUNNING")
    response = api.client.get(path, headers=alice)
    assert response.status_code == 404 and "not uploaded" in response.json()["detail"]

    api.storage.put(key)  # the agent's PUT
    api.event(node, attempt_id, status="SUCCEEDED")
    response = api.client.get(path, headers=alice)
    assert response.status_code == 200, response.text
    assert response.json()["url"] == f"http://storage.invalid/xgpu/{key}?signature=fake"

    assert api.client.get(path, headers=bob).status_code == 403
    assert api.client.get(f"/jobs/{job['id']}/attempts/999999/log", headers=alice).status_code == 404


def test_job_log_summary_returns_the_tail_as_lines(api):
    alice = api.user("alice")
    node = api.server(alice)
    model = api.blend_model(alice)
    job = api.render_job(alice, model["id"], frame_start=1, frame_end=2, frames_per_task=2)
    api.schedule()
    attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]
    api.event(node, attempt_id, status="RUNNING", log_lines=["Python was not found", "exit 9009"])
    api.event(node, attempt_id, log_lines=["third line"])

    summary = api.client.get(f"/jobs/{job['id']}/logs", headers=alice)
    assert summary.status_code == 200, summary.text
    expected = ["Python was not found", "exit 9009", "third line"]
    assert summary.json()["log_tail"] == expected
    assert summary.json()["attempts"][0]["log_tail"] == expected
