import pytest

from xgpu.workloads.blender_render import BlenderRender, BlenderRenderParams, frame_chunks


def test_frame_chunks_cover_the_range_exactly():
    assert frame_chunks(1, 10, 4) == [(1, 4), (5, 8), (9, 10)]
    assert frame_chunks(5, 5, 10) == [(5, 5)]


def test_plan_makes_one_group_per_chunk():
    groups = BlenderRender().plan(BlenderRenderParams(model_id=1, frame_start=1, frame_end=25, frames_per_task=10))
    assert [g.tasks[0].spec for g in groups] == [
        {"frame_start": 1, "frame_end": 10},
        {"frame_start": 11, "frame_end": 20},
        {"frame_start": 21, "frame_end": 25},
    ]
    assert all(len(g.tasks) == 1 for g in groups)


def test_command_uses_blender_cli():
    params = BlenderRenderParams(model_id=1, resolution_x=1920, resolution_y=1080, samples=64, device="CUDA")
    command = BlenderRender().build_command(params, 3, 7)
    assert command[:3] == ["blender", "-b", "/work/in/scene.blend"]
    expr = command[command.index("--python-expr") + 1]
    assert "s.render.resolution_x = 1920" in expr and "s.cycles.samples = 64" in expr
    assert command[command.index("-s") + 1] == "3" and command[command.index("-e") + 1] == "7"
    assert command.index("-a") < command.index("--")
    assert command[-2:] == ["--cycles-device", "CUDA"]


def test_eevee_has_no_cycles_device():
    command = BlenderRender().build_command(BlenderRenderParams(model_id=1, engine="BLENDER_EEVEE"), 1, 1)
    assert "--cycles-device" not in command
    assert "--python-expr" not in command


def test_cpu_render_does_not_need_a_gpu():
    workload = BlenderRender()
    assert workload.requirements(BlenderRenderParams(model_id=1, device="CPU")).gpu is False
    assert workload.requirements(BlenderRenderParams(model_id=1)).gpu is True


def test_frame_range_is_validated():
    with pytest.raises(ValueError):
        BlenderRenderParams(model_id=1, frame_start=10, frame_end=1)


def test_job_validation_through_api(api):
    alice = api.user("alice")
    bob = api.user("bob")
    obj_model = api.blend_model(alice, name="mesh", extension="obj")
    response = api.client.post(
        "/jobs", json={"workload_type": "blender-render", "params": {"model_id": obj_model["id"]}}, headers=alice
    )
    assert response.status_code == 422

    blend = api.blend_model(alice)
    response = api.client.post(
        "/jobs", json={"workload_type": "blender-render", "params": {"model_id": blend["id"]}}, headers=bob
    )
    assert response.status_code == 403

    response = api.client.post("/jobs", json={"workload_type": "nope", "params": {}}, headers=alice)
    assert response.status_code == 400

    response = api.client.post(
        "/jobs", json={"workload_type": "blender-render", "params": {"model_id": 9999}}, headers=alice
    )
    assert response.status_code == 404
