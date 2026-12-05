"""image-generation: a diffusers model of the AI catalog renders images from prompts."""

import io
import json

import pytest
from PIL import Image

from xgpu.workloads.image_generation import ImageGeneration, image_seed


def ai_model(api, storage, headers, **body):
    model = api.client.post("/ai/models", json={"name": "sd-tiny", **body}, headers=headers).json()
    for name in ("model_index.json", "unet/config.json", "unet/diffusion_pytorch_model.safetensors"):
        storage.put(model["path"] + name, b"{}")
    return model


def generate(api, headers, model, **params):
    body = {"workload_type": "image-generation", "params": {"ai_model_id": model["id"], "prompts": ["a red car"], **params}}
    return api.client.post("/jobs", json=body, headers=headers)


def script_args(assignment) -> dict:
    line = assignment["command"][2].splitlines()[1]  # ARGS = json.loads('...')
    return json.loads(eval(line.split("json.loads(", 1)[1][:-1]))  # noqa: S307 - our own repr


def png(colour) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (32, 32), colour).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"prompts": []}, "at least 1"),
        ({"prompts": ["  "]}, "must not be empty"),
        ({"prompts": ["x" * 2_000] * 20}, "KiB together"),
        ({"width": 500}, "multiple of 8"),
        ({"steps": 0}, "greater than or equal"),
    ],
)
def test_invalid_params_are_rejected(api, storage, params, error):
    alice = api.user("alice")
    response = generate(api, alice, ai_model(api, storage, alice), **params)
    assert response.status_code == 422 and error in response.text


def test_someone_elses_private_model_cannot_be_used(api, storage):
    alice, bob = api.user("alice"), api.user("bob")
    assert generate(api, bob, ai_model(api, storage, alice)).status_code == 403
    assert generate(api, bob, ai_model(api, storage, alice, is_public=True)).status_code == 201


def test_chunks_cycle_the_prompts_with_a_seed_per_image(api, storage):
    alice = api.user("alice")
    model = ai_model(api, storage, alice)
    node = api.server(alice, capabilities=("image-generation",))
    prompts = ["a red car", "a blue boat", "a green tree"]
    job = generate(api, alice, model, prompts=prompts, images=5, images_per_task=4, seed=7, width=768).json()
    assert len(api.job(alice, job["id"])["tasks"]) == 2

    api.schedule()
    (first,) = api.heartbeat(node)["assignments"]
    assert first["image"] == "xgpu-inference:2" and first["env"]["HF_HUB_OFFLINE"] == "1"
    assert [i["path"] for i in first["inputs"]] == [
        "/work/in/model/model_index.json",
        "/work/in/model/unet/config.json",
        "/work/in/model/unet/diffusion_pytorch_model.safetensors",
    ]
    args = script_args(first)
    assert args["model"] == "/work/in/model" and args["device"] == "CUDA" and args["width"] == 768
    assert args["prompts"] == prompts
    assert args["items"] == [{"index": i, "prompt": i % 3, "seed": image_seed(7, i)} for i in range(4)]
    assert len({item["seed"] for item in args["items"]}) == 4
    assert image_seed(7, 2) == image_seed(7, 2) != image_seed(8, 2)


def test_a_finished_job_is_a_dataset_of_images_and_metadata(api, storage):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("image-generation",), gpu_memory_mb=0)
    job = generate(api, alice, ai_model(api, storage, alice), images=3, images_per_task=2, device="CPU", name="cars")
    assert job.status_code == 201, job.text
    api.schedule()
    for assignment in api.heartbeat(node)["assignments"]:
        api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    api.schedule()
    for assignment in api.heartbeat(node)["assignments"]:
        api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job.json()["id"])["result"]
    assert result["images"] == 3 and result["metadata_files"] == 2
    made = api.client.get(f"/datasets/{result['dataset_id']}", headers=alice).json()
    assert made["name"] == "cars" and made["sealed_at"] and made["file_count"] == 5


class _Job:
    user_id, id = 1, "job"


class _Task:
    def __init__(self, task_id, start, end):
        self.id, self.spec = task_id, {"start": start, "end": end}


def test_a_regenerated_image_agrees_within_the_tolerance(storage):
    workload, job = ImageGeneration(), _Job()
    task, check = _Task(1, 0, 3), _Task(2, 2, 2)
    original = workload.output_prefix(job) + "images/img_000002.png"
    regenerated = "1/checks/job/2/images/img_000002.png"
    storage.put(original, png((200, 30, 30)))
    storage.put(regenerated, png((205, 32, 28)))  # a few levels off: another GPU
    assert workload.compare(storage, job, task, check) is None
    storage.put(regenerated, png((30, 30, 200)))  # another picture
    assert "differ" in workload.compare(storage, job, task, check)


def test_the_container_script_compiles():
    compile(ImageGeneration.script, "generate.py", "exec")
