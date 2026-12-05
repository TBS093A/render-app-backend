"""lora-finetune: a language model of the AI catalog fine-tuned on a dataset of texts."""

import json

import pytest

from xgpu.workloads.lora_finetune import LoraFinetune
from xgpu.workloads.outputs import stored_metrics

BASE_MODEL = ("config.json", "model.safetensors", "tokenizer.json")
TEXTS = {"a.txt": b"one example", "b.jsonl": b'{"text": "two"}\n{"prompt": "q", "completion": "a"}\n', "c.png": b""}


def finetune(api, headers, model, data, **params):
    params = {"ai_model_id": model["id"], "dataset_id": data["id"], **params}
    body = {"workload_type": "lora-finetune", "params": params}
    return api.client.post("/jobs", json=body, headers=headers)


def script_args(assignment) -> dict:
    line = assignment["command"][2].splitlines()[1]  # ARGS = json.loads('...')
    return json.loads(eval(line.split("json.loads(", 1)[1][:-1]))  # noqa: S307 - our own repr


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"load_in_4bit": True, "device": "CPU"}, "needs device CUDA"),
        ({"load_in_4bit": True, "merge": True}, "cannot be merged"),
        ({"eval_fraction": 1}, "less than 1"),
        ({"lora_r": 0}, "greater than or equal"),
    ],
)
def test_invalid_params_are_rejected(api, params, error):
    alice = api.user("alice")
    response = finetune(api, alice, api.ai_model(alice, BASE_MODEL), api.dataset(alice, TEXTS), **params)
    assert response.status_code == 422 and error in response.text


def test_a_dataset_without_training_texts_is_rejected(api):
    alice = api.user("alice")
    response = finetune(api, alice, api.ai_model(alice, BASE_MODEL), api.dataset(alice, {"x.png": b""}))
    assert response.status_code == 422 and "no input files" in response.text


def test_one_task_trains_on_the_texts_of_the_dataset(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("lora-finetune",))
    job = finetune(api, alice, api.ai_model(alice, BASE_MODEL), api.dataset(alice, TEXTS), epochs=2, lora_r=16)
    assert job.status_code == 201, job.text
    assert len(api.job(alice, job.json()["id"])["tasks"]) == 1

    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert [i["path"] for i in assignment["inputs"]] == [
        "/work/in/model/config.json",
        "/work/in/model/model.safetensors",
        "/work/in/model/tokenizer.json",
        "/work/in/items/000000.txt",
        "/work/in/items/000001.jsonl",
    ]
    assert assignment["progress"]["pattern"] == r"Progress:(\d+)" and assignment["progress"]["frame_end"] == 1000
    args = script_args(assignment)
    assert args["model"] == "/work/in/model" and args["items"] == "/work/in/items" and args["out"] == "/work/out"
    assert args["epochs"] == 2 and args["lora_r"] == 16 and args["merge"] is False
    assert assignment["outputs"]["prefix"].endswith(f"/ai_models/jobs/{job.json()['id']}/")


def test_the_trained_model_is_a_new_ai_model_with_its_metrics_as_the_result(api, storage):
    alice = api.user("alice")
    node = api.server(alice, capabilities=("lora-finetune",), gpu_memory_mb=0)
    base = api.ai_model(alice, BASE_MODEL)
    job = finetune(api, alice, base, api.dataset(alice, TEXTS), name="tuned", merge=True, device="CPU").json()
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    prefix = assignment["outputs"]["prefix"]
    storage.put(prefix + "adapter_model.safetensors", b"weights")
    storage.put(prefix + "metrics.json", json.dumps({"eval_loss": 1.25, "train_loss": 1.5, "steps": 4}).encode())
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    assert result["metrics"] == {"eval_loss": 1.25, "train_loss": 1.5, "steps": 4}
    assert result["base_ai_model_id"] == base["id"] and result["merged"] is True
    tuned = api.client.get(f"/ai/models/{result['ai_model_id']}", headers=alice).json()
    assert tuned["name"] == "tuned" and tuned["path"] == prefix == result["path"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, {}),
        (b"not json", {}),
        (b"[1, 2]", {}),
        (b'{"eval_loss": 0.5, "note": "x", "ok": true, "inf": 1e999}', {"eval_loss": 0.5}),
    ],
)
def test_metrics_written_by_the_node_are_read_defensively(storage, content, expected):
    if content is not None:
        storage.put("m.json", content)
    assert stored_metrics(storage, "m.json") == expected


def test_training_is_not_verified_by_a_rerun():
    assert LoraFinetune().check_spec(None, {"start": 0, "end": 3}, None) is None


def test_the_container_script_compiles():
    compile(LoraFinetune.script, "finetune.py", "exec")
