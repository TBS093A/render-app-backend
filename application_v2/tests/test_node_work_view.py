"""GET /agent/v1/work: what a node runs now and the pending work it could take (for its desktop)."""


def _work(api, node) -> dict:
    response = api.client.get("/agent/v1/work", headers=node["agent"])
    assert response.status_code == 200, response.text
    return response.json()


def test_the_node_sees_its_running_attempt_and_its_queue(api):
    alice = api.user("alice")
    node = api.server(alice, tasks_limit=1)
    model = api.blend_model(alice)
    first = api.render_job(alice, model["id"], frame_start=1, frame_end=1)
    second = api.render_job(alice, model["id"], frame_start=1, frame_end=1)
    api.schedule()
    attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]
    api.event(node, attempt_id, status="RUNNING", progress=0.25)

    work = _work(api, node)
    [active] = work["active"]
    assert (active["job_id"], active["status"], active["progress"]) == (first["id"], "RUNNING", 0.25)
    [queued] = work["queue"]
    assert (queued["own"], queued["job_id"], queued["workload_type"], queued["tasks"]) == (
        True,
        second["id"],
        "blender-render",
        1,
    )


def test_another_users_job_on_a_shared_node_is_shown_without_its_id(api):
    alice, bob = api.user("alice"), api.user("bob")
    node = api.server(bob, shared=True, tasks_limit=1)
    model = api.blend_model(alice)
    api.render_job(alice, model["id"], frame_start=1, frame_end=1)

    [queued] = _work(api, node)["queue"]
    assert queued["own"] is False and queued["job_id"] is None and queued["pending_detail"] is None
    assert queued["workload_type"] == "blender-render"


def test_work_the_node_cannot_take_is_not_in_its_queue(api):
    alice, bob = api.user("alice"), api.user("bob")
    private = api.server(bob, name="private")  # not shared: alice's job may not run there
    other_capability = api.server(alice, name="encoder", capabilities=("video-encode",))
    model = api.blend_model(alice)
    api.render_job(alice, model["id"], frame_start=1, frame_end=1)

    assert _work(api, private)["queue"] == []
    assert _work(api, other_capability)["queue"] == []


def test_the_view_needs_a_node_token(api):
    alice = api.user("alice")
    assert api.client.get("/agent/v1/work", headers=alice).status_code == 401
