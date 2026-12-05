"""Pipelines: render -> video as one submission; the next step starts when the previous succeeded."""

BOTH = ("blender-render", "video-encode")


def render_then_video(model_id: int, frames: int = 3, **video) -> list[dict]:
    return [
        {
            "workload_type": "blender-render",
            "params": {"model_id": model_id, "frame_start": 1, "frame_end": frames, "frames_per_task": frames},
        },
        {"workload_type": "video-encode", "params": {"device": "CPU", **video}},
    ]


def submit(api, user, steps, expected=201, **body) -> dict:
    response = api.client.post("/pipelines", json={"steps": steps, **body}, headers=user)
    assert response.status_code == expected, response.text
    return response.json()


def pipeline(api, user, pipeline_id) -> dict:
    response = api.client.get(f"/pipelines/{pipeline_id}", headers=user)
    assert response.status_code == 200, response.text
    return response.json()


def run_assignment(api, node, status="SUCCEEDED", **event) -> dict:
    """Schedule, take the node's assignment and report it finished."""
    api.schedule()
    assignment = api.heartbeat(node)["assignments"][0]
    api.event(node, assignment["attempt_id"], status="RUNNING")
    api.event(node, assignment["attempt_id"], status=status, **event)
    return assignment


def upload_frames(api, render_job: dict, count: int) -> None:
    for frame in range(1, count + 1):
        api.storage.put(f"{render_job['result']['path']}frame_{frame:04d}.png")


def test_render_then_video_runs_as_one_submission(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=BOTH)
    model = api.blend_model(alice)

    created = submit(api, alice, render_then_video(model["id"], fps=30), name="trailer")
    assert created["status"] == "PENDING" and created["current_step"] == 0
    first, second = created["steps"]
    assert first["job"]["workload_type"] == "blender-render" and first["job"]["pipeline_step"] == 0
    assert second["job"] is None  # starts after the render

    assert run_assignment(api, node)["workload_type"] == "blender-render"
    render_job = api.job(alice, first["job"]["id"])
    assert render_job["pipeline_id"] == created["id"]
    upload_frames(api, render_job, 3)

    api.schedule()  # the render succeeded: the video step is submitted with the render's id
    state = pipeline(api, alice, created["id"])
    assert state["status"] == "RUNNING" and state["current_step"] == 1
    video_job = state["steps"][1]["job"]
    assert video_job["params"]["render_id"] == render_job["result"]["render_id"]
    assert video_job["params"]["fps"] == 30

    assignment = run_assignment(api, node)
    assert assignment["workload_type"] == "video-encode"
    api.schedule()
    done = pipeline(api, alice, created["id"])
    assert done["status"] == "SUCCEEDED" and done["finished_at"]
    assert done["result"]["video"] == render_job["result"]["path"] + "video/video.mp4"

    listed = api.client.get("/pipelines", headers=alice).json()
    assert [p["id"] for p in listed["items"]] == [created["id"]]
    assert api.client.get("/pipelines", headers=api.user("bob")).json()["total_count"] == 0


def test_next_step_that_cannot_start_fails_the_pipeline(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=BOTH)
    model = api.blend_model(alice)
    created = submit(api, alice, render_then_video(model["id"]))

    run_assignment(api, node)  # the render "succeeds" but uploads no frames
    api.schedule()
    state = pipeline(api, alice, created["id"])
    assert state["status"] == "FAILED"
    assert state["error"].startswith("step 2 (video-encode) could not start:") and "no frames" in state["error"]
    assert state["steps"][0]["job"]["status"] == "SUCCEEDED"  # the render is kept
    assert state["steps"][1]["job"] is None


def test_failed_step_fails_the_pipeline(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=BOTH)
    model = api.blend_model(alice)
    created = submit(api, alice, render_then_video(model["id"]))

    for _ in range(3):  # every attempt fails -> the job fails
        run_assignment(api, node, status="FAILED", error="blender crashed")
    api.schedule()
    state = pipeline(api, alice, created["id"])
    assert state["status"] == "FAILED" and state["error"].startswith("step 1 (blender-render) failed:")
    assert state["steps"][1]["job"] is None


def test_cancel_stops_the_current_step(api):
    alice = api.user("alice")
    bob = api.user("bob")
    node = api.server(alice, capabilities=BOTH)
    model = api.blend_model(alice)
    created = submit(api, alice, render_then_video(model["id"]))
    api.schedule()
    attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]

    assert api.client.post(f"/pipelines/{created['id']}/cancel", headers=bob).status_code == 403
    response = api.client.post(f"/pipelines/{created['id']}/cancel", headers=alice)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "CANCELLED"
    assert response.json()["steps"][0]["job"]["status"] == "CANCELLED"
    assert api.heartbeat(node, running=[attempt_id])["cancel"] == [attempt_id]

    api.schedule()  # nothing more happens to a finished pipeline
    assert pipeline(api, alice, created["id"])["status"] == "CANCELLED"


def test_cancelling_the_step_job_cancels_the_pipeline(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    created = submit(api, alice, render_then_video(model["id"]))
    api.client.post(f"/jobs/{created['steps'][0]['job']['id']}/cancel", headers=alice)
    api.schedule()
    assert pipeline(api, alice, created["id"])["status"] == "CANCELLED"


def test_invalid_pipelines_are_refused_up_front(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    render, video = render_then_video(model["id"])

    detail = submit(api, alice, [video, render], expected=422)["detail"]
    assert detail == "step 2 (blender-render) cannot follow video-encode"
    bound = {**video, "params": {"render_id": 1}}
    assert "render_id comes from the previous step" in submit(api, alice, [render, bound], expected=422)["detail"]
    bad = {**video, "params": {"fps": 0}}
    assert submit(api, alice, [render, bad], expected=422)["detail"].startswith("step 2 (video-encode): fps:")
    submit(api, alice, [], expected=422)
    submit(api, alice, [{"workload_type": "nope", "params": {}}], expected=400)
    submit(api, alice, [{**render, "params": {"model_id": 999_999}}, video], expected=404)
    assert api.client.get("/pipelines", headers=alice).json()["total_count"] == 0


def test_idempotency_key_returns_the_first_pipeline(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    steps = render_then_video(model["id"])
    headers = {**alice, "Idempotency-Key": "trailer-1"}
    first = api.client.post("/pipelines", json={"steps": steps}, headers=headers)
    again = api.client.post("/pipelines", json={"steps": steps}, headers=headers)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["id"] == again.json()["id"]


def test_workloads_tell_what_they_can_follow(api):
    alice = api.user("alice")
    workloads = {w["name"]: w for w in api.client.get("/workloads", headers=alice).json()}
    assert workloads["video-encode"]["chains_from"] == {"blender-render": {"render_id": "render_id"}}
    assert workloads["blender-render"]["chains_from"] == {}
