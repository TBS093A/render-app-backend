import ast
import io
import random

import pytest
from PIL import Image

from xgpu.workloads.blender_synthetic import (
    BlenderSynthetic,
    BlenderSyntheticParams,
    image_file,
    index_chunks,
)

WORKLOAD = BlenderSynthetic()


def python_of(command: list[str]) -> str:
    return command[command.index("--python-expr") + 1]


def args_of(python: str) -> dict:
    """The ARGS line the backend puts in front of the script, evaluated like Blender would."""
    line = next(line for line in python.splitlines() if line.startswith("ARGS = "))
    namespace: dict = {}
    exec("import json\n" + line, namespace)  # noqa: S102 - test of generated code
    return namespace["ARGS"]


def test_images_are_split_into_index_chunks():
    assert index_chunks(10, 4) == [(0, 3), (4, 7), (8, 9)]
    assert index_chunks(1, 25) == [(0, 0)]
    groups = WORKLOAD.plan(BlenderSyntheticParams(model_id=1, images=60, images_per_task=25))
    assert [g.tasks[0].spec for g in groups] == [{"start": 0, "end": 24}, {"start": 25, "end": 49}, {"start": 50, "end": 59}]


def test_ranges_are_validated():
    with pytest.raises(ValueError, match="camera_distance_min"):
        BlenderSyntheticParams(model_id=1, camera_distance_min=4, camera_distance_max=2)
    with pytest.raises(ValueError):
        BlenderSyntheticParams(model_id=1, images=0)
    with pytest.raises(ValueError, match="CYCLES"):  # EEVEE has no object index pass
        BlenderSyntheticParams(model_id=1, engine="BLENDER_EEVEE")
    assert BlenderSyntheticParams(model_id=1, engine="BLENDER_EEVEE", segmentation=False).segmentation is False


def test_command_runs_the_script_with_its_arguments():
    params = BlenderSyntheticParams(
        model_id=1, seed=7, collection="Props", resolution_x=640, resolution_y=480, samples=16, device="CPU"
    )
    command = WORKLOAD.build_command(params, 25, 49)
    assert command[:3] == ["blender", "-b", "/work/in/scene.blend"]
    assert command[-2:] == ["--cycles-device", "CPU"]
    assert "-a" not in command  # the script renders, not the animation player

    python = python_of(command)
    ast.parse(python)  # settings + ARGS + script form one valid program
    assert "s.render.resolution_x = 640" in python and "s.cycles.samples = 16" in python
    args = args_of(python)
    assert args == {
        "out": "/work/out",
        "start": 25,
        "end": 49,
        "seed": 7,
        "collection": "Props",
        "segmentation": True,
        "object_yaw_max": 0.0,
        "material_variation": 0.0,
        "object_scatter": 0.0,
        "physics_drop": False,
        "keypoints": False,
        "random_background": False,
        "backgrounds": {},
        "camera_distance": [1.1, 2.5],
        "camera_elevation": [5.0, 60.0],
        "focal_length": [35.0, 50.0],
        "sun_strength": [1.0, 5.0],
        "background_strength": [0.2, 1.5],
    }


def test_domain_randomisation_reaches_the_script():
    params = BlenderSyntheticParams(
        model_id=1, object_yaw_max=45, material_variation=0.3, random_background=True, background_strength_max=3
    )
    args = args_of(python_of(WORKLOAD.build_command(params, 0, 0)))
    assert args["object_yaw_max"] == 45 and args["material_variation"] == 0.3
    assert args["random_background"] is True and args["background_strength"] == [0.2, 3.0]
    with pytest.raises(ValueError, match="background_strength_min"):
        BlenderSyntheticParams(model_id=1, background_strength_min=2, background_strength_max=1)
    with pytest.raises(ValueError):
        BlenderSyntheticParams(model_id=1, material_variation=1.5)


def test_quotes_in_parameters_cannot_break_out_of_the_arguments():
    params = BlenderSyntheticParams(model_id=1, collection="x'); import os; os.system('id') #")
    python = python_of(WORKLOAD.build_command(params, 0, 0))
    assert args_of(python)["collection"] == params.collection
    calls = {node.func.attr for node in ast.walk(ast.parse(python)) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert "system" not in calls  # the text stays inside a string literal


def test_cpu_needs_no_gpu():
    assert WORKLOAD.requirements(BlenderSyntheticParams(model_id=1, device="CPU")).gpu is False
    assert WORKLOAD.requirements(BlenderSyntheticParams(model_id=1)).gpu is True


def test_a_check_re_generates_one_image_of_the_chunk():
    spec = WORKLOAD.check_spec(BlenderSyntheticParams(model_id=1), {"start": 25, "end": 49}, random.Random(3))
    assert spec["start"] == spec["end"] and 25 <= spec["start"] <= 49


def png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_dataset_job_through_the_api(api, storage):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice, capabilities=("blender-synthetic",))
    response = api.client.post(
        "/jobs",
        json={"workload_type": "blender-synthetic", "params": {"model_id": model["id"], "images": 3, "images_per_task": 2}},
        headers=alice,
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert [t["spec"] for t in job["tasks"]] == [{"start": 0, "end": 1}, {"start": 2, "end": 2}]

    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    prefix = f"{job['user_id']}/datasets/{job['id']}/"
    assert assignment["outputs"]["prefix"] == f"{prefix}attempts/{assignment['attempt_id']}/"
    assert assignment["progress"]["pattern"] == r"Synth:(\d+)"
    assert assignment["inputs"][0]["path"] == "/work/in/scene.blend"
    api.event(node, assignment["attempt_id"], status="RUNNING")
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    api.schedule()
    (second,) = api.heartbeat(node)["assignments"]
    api.event(node, second["attempt_id"], status="SUCCEEDED")

    done = api.job(alice, job["id"])
    assert done["status"] == "SUCCEEDED"
    assert done["result"] == {
        "path": prefix, "dataset_id": done["result"]["dataset_id"], "images": 3, "label_files": 2, "seed": 0
    }

    # the files, as the node would have uploaded them, through GET /jobs/{id}/outputs
    for name in ("images/img_000000.png", "images/img_000001.png", "images/img_000002.png",
                 "labels/coco_000000_000001.json", "labels/coco_000002_000002.json"):  # fmt: skip
        storage.put(prefix + name)
    outputs = api.client.get(f"/jobs/{job['id']}/outputs?folder=labels/", headers=alice).json()
    assert outputs["total_count"] == 2
    assert [f["name"] for f in outputs["items"]] == ["labels/coco_000000_000001.json", "labels/coco_000002_000002.json"]
    assert outputs["items"][0]["url"].endswith(prefix + "labels/coco_000000_000001.json?signature=fake")
    second_page = api.client.get(f"/jobs/{job['id']}/outputs?limit=2&page=2", headers=alice).json()
    assert second_page["total_count"] == 5 and [f["name"] for f in second_page["items"]] == ["images/img_000002.png", "labels/coco_000000_000001.json"]
    assert api.client.get(f"/jobs/{job['id']}/outputs?folder=../", headers=alice).status_code == 422
    bob = api.user("bob")
    assert api.client.get(f"/jobs/{job['id']}/outputs", headers=bob).status_code in (403, 404)


def test_check_compares_the_re_generated_image(api, storage):
    job = type("J", (), {"user_id": 1, "id": "j1", "params": {"model_id": 1}})()
    check = type("T", (), {"id": 9, "spec": {"start": 4, "end": 4}})()
    original = f"1/datasets/j1/{image_file(4)}"
    again = f"1/checks/j1/9/{image_file(4)}"
    storage.put(original, png((90, 90, 90)))
    storage.put(again, png((90, 90, 90)))
    assert WORKLOAD.compare(storage, job, None, check) is None
    storage.put(again, png((0, 0, 0)))
    assert "img_000004.png" in WORKLOAD.compare(storage, job, None, check)


def test_placement_and_keypoints_reach_the_script():
    params = BlenderSyntheticParams(model_id=1, object_scatter=1.5, physics_drop=True, keypoints=True)
    args = args_of(python_of(WORKLOAD.build_command(params, 0, 9)))
    assert (args["object_scatter"], args["physics_drop"], args["keypoints"]) == (1.5, True, True)
