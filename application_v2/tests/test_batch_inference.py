"""batch-inference: an AI model of the catalog over the files of a sealed dataset."""

import json

import pytest

from xgpu.verification.records import disagreement, record
from xgpu.workloads.batch_inference import BatchInference, item_chunks
from xgpu.workloads.inputs import local_path


def dataset(api, storage, headers, files: dict[str, bytes], name="inputs") -> dict:
    created = api.client.post("/datasets", json={"name": name}, headers=headers).json()
    for file, data in files.items():
        storage.put(created["path"] + file, data)
    if files:
        sealed = api.client.post(f"/datasets/{created['id']}/seal", headers=headers)
        assert sealed.status_code == 200, sealed.text
        return sealed.json()
    return created


def ai_model(api, storage, headers, files=("config.json", "model.safetensors", "tokenizer/vocab.txt"), **body):
    model = api.client.post("/ai/models", json={"name": "minilm", **body}, headers=headers).json()
    for name in files:
        storage.put(model["path"] + name, b"{}")
    return model


def infer(api, headers, model, data, **params):
    return api.client.post(
        "/jobs",
        json={
            "workload_type": "batch-inference",
            "params": {"ai_model_id": model["id"], "dataset_id": data["id"], "task": "embeddings", **params},
        },
        headers=headers,
    )


def script_args(assignment) -> dict:
    python = assignment["command"][2]
    line = python.splitlines()[1]  # ARGS = json.loads('...')
    return json.loads(eval(line.split("json.loads(", 1)[1][:-1]))  # noqa: S307 - our own repr


def test_inputs_must_be_readable_and_match_the_task(api, storage):
    alice, bob = api.user("alice"), api.user("bob")
    model = ai_model(api, storage, alice)
    texts = dataset(api, storage, alice, {"a.txt": b"hello", "b.png": b"x"})
    assert infer(api, alice, {"id": 999_999}, texts).status_code == 404
    assert infer(api, bob, model, dataset(api, storage, bob, {"x.txt": b"1"})).status_code == 403  # alice's model
    assert "Seal" in infer(api, alice, model, dataset(api, storage, alice, {})).text
    audio = infer(api, alice, model, texts, task="transcription")
    assert audio.status_code == 422 and "mp3" in audio.text  # no audio files in the dataset
    empty_model = api.client.post("/ai/models", json={"name": "empty"}, headers=alice).json()
    assert "no files" in infer(api, alice, empty_model, texts).text
    assert infer(api, alice, model, texts, task="translation").status_code == 422


@pytest.mark.parametrize("name", ["../escape.bin", "a/../b", "./a", "we ird.json", "x/$(id)", "a//b"])
def test_model_file_names_are_checked(api, storage, name):
    alice = api.user("alice")
    model = ai_model(api, storage, alice, files=("config.json", name))
    response = infer(api, alice, model, dataset(api, storage, alice, {"a.txt": b"1"}))
    assert response.status_code == 422 and "cannot be used" in response.text


def test_hidden_files_of_a_model_are_not_downloaded(api, storage):
    alice = api.user("alice")
    model = ai_model(api, storage, alice, files=("config.json", ".cache/huggingface/x.lock", ".gitattributes"))
    node = api.server(alice, capabilities=("batch-inference",))
    assert infer(api, alice, model, dataset(api, storage, alice, {"a.txt": b"1"})).status_code == 201
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert [i["path"] for i in assignment["inputs"]][0] == "/work/in/model/config.json"
    assert not any("/." in i["path"] for i in assignment["inputs"])


def test_each_task_gets_the_model_and_its_own_files(api, storage):
    alice = api.user("alice")
    model = ai_model(api, storage, alice)
    names = [f"doc{n}.txt" for n in range(5)] + ["skip.png"]
    data = dataset(api, storage, alice, {name: name.encode() for name in names})
    node = api.server(alice, capabilities=("batch-inference",), gpu_memory_mb=8192)
    response = infer(api, alice, model, data, items_per_task=2, batch_size=4)
    assert response.status_code == 201, response.text
    assert len(api.job(alice, response.json()["id"])["tasks"]) == 3  # 5 texts: 2 + 2 + 1

    api.schedule()
    first, *_ = sorted(api.heartbeat(node)["assignments"], key=lambda a: script_args(a)["items"][0]["index"])
    assert first["image"] == "xgpu-inference:2"
    assert first["command"][:2] == ["python", "-c"]
    assert first["env"] == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    paths = [i["path"] for i in first["inputs"]]
    model_files = ["config.json", "model.safetensors", "tokenizer/vocab.txt"]
    assert paths[:3] == [f"/work/in/model/{name}" for name in model_files]
    keys = [data["path"] + name for name in names[:-1]]
    assert paths[3:] == [local_path("/work/in/items", keys, 0), local_path("/work/in/items", keys, 1)]

    args = script_args(first)
    assert args["task"] == "embeddings" and args["device"] == "CUDA" and args["batch_size"] == 4
    assert args["items"] == [
        {"index": 0, "path": "/work/in/items/000000.txt", "name": "doc0.txt"},
        {"index": 1, "path": "/work/in/items/000001.txt", "name": "doc1.txt"},
    ]
    assert args["out"] == "/work/out/results/000000_000001.jsonl"


def test_cpu_jobs_need_no_gpu_and_finish_as_a_dataset(api, storage):
    alice = api.user("alice")
    model = ai_model(api, storage, alice)
    data = dataset(api, storage, alice, {"a.jpg": b"1", "b.png": b"2"})
    node = api.server(alice, capabilities=("batch-inference",), gpu_memory_mb=0)
    job = infer(api, alice, model, data, task="caption", device="CPU", name="captions").json()
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    assert result["task"] == "caption" and result["files"] == 2 and result["result_files"] == 1
    made = api.client.get(f"/datasets/{result['dataset_id']}", headers=alice).json()
    assert made["name"] == "captions" and made["sealed_at"] and made["file_count"] == 1
    assert made["path"] == result["path"] == f"{alice_id(api, alice)}/datasets/{job['id']}/"


def alice_id(api, headers) -> int:
    return api.client.get("/users/me", headers=headers).json()["id"]


def test_long_names_split_chunks_so_the_command_line_stays_small():
    prefix = "1/datasets/1/"
    short = [prefix + f"{n}.txt" for n in range(10)]
    assert item_chunks(short, prefix, 4) == [(0, 3), (4, 7), (8, 9)]
    long = [prefix + "x" * 4000 + f"{n}.txt" for n in range(30)]
    chunks = item_chunks(long, prefix, 1000)
    assert len(chunks) > 1 and chunks[0][0] == 0 and chunks[-1][1] == 29
    assert all(end >= start for start, end in chunks)
    assert item_chunks([], prefix, 5) == []


def test_the_container_script_compiles():
    compile(BatchInference.script, "batch.py", "exec")


@pytest.mark.parametrize(
    ("original", "check", "agrees"),
    [
        ({"embedding": [0.6, 0.8]}, {"embedding": [0.6001, 0.7999]}, True),
        ({"embedding": [0.6, 0.8]}, {"embedding": [0.8, -0.6]}, False),
        ({"embedding": [0.6, 0.8]}, {"embedding": [0.6]}, False),
        ({"text": "A cat on a  mat."}, {"text": "a cat on a mat."}, True),
        ({"text": "a cat sitting on a red mat"}, {"text": "a cat sitting on the red mat"}, True),
        ({"text": "a cat on a mat"}, {"text": "two dogs in a park"}, False),
        ({"labels": [{"label": "cat", "score": 0.9}]}, {"labels": [{"label": "cat", "score": 0.88}]}, True),
        ({"labels": [{"label": "cat", "score": 0.9}]}, {"labels": [{"label": "dog", "score": 0.9}]}, False),
    ],
)
def test_results_agree_within_a_tolerance(original, check, agrees):
    assert (disagreement(original, check) is None) is agrees


def test_records_are_found_by_index():
    data = b'{"index": 4, "file": "a", "text": "x"}\n\n{"index": 5, "file": "b", "text": "y"}\n'
    assert record(data, 5)["file"] == "b"
    with pytest.raises(LookupError):
        record(data, 6)
