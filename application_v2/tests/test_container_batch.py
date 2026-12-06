"""container-batch: a command in an allowed image, as replicas with their own seeds."""

import json
from dataclasses import replace

import pytest

from xgpu import config
from xgpu.workloads.container_batch import image_allowed, mean_metrics, task_seed

GROMACS = "gromacs/gromacs"


@pytest.fixture(autouse=True)
def allowed_images(monkeypatch):
    settings = replace(config.get_settings(), container_images=(GROMACS, "python:3.12-slim"))
    monkeypatch.setattr("xgpu.workloads.container_batch.get_settings", lambda: settings)


def run(api, headers, **params):
    params = {"image": "python:3.12-slim", "command": ["python", "-V"], **params}
    body = {"workload_type": "container-batch", "params": params}
    return api.client.post("/jobs", json=body, headers=headers)


def test_only_allowed_images_run():
    allowed = (GROMACS, "python:3.12-slim")
    assert image_allowed("gromacs/gromacs:2024.3", allowed) and image_allowed("gromacs/gromacs@sha256:ab", allowed)
    assert image_allowed("python:3.12-slim", allowed) and not image_allowed("python:3.13", allowed)
    assert not image_allowed("gromacs/gromacs-evil:1", allowed) and not image_allowed("ubuntu", allowed)


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"image": "ubuntu:24.04"}, "not allowed"),
        ({"command": []}, "at least 1"),
        ({"command": ["x" * 17_000]}, "KiB of command"),
        ({"tasks": 0}, "greater than or equal"),
    ],
)
def test_invalid_params_are_rejected(api, params, error):
    alice = api.user("alice")
    response = run(api, alice, **params)
    assert response.status_code == 422 and error in response.text


def test_replicas_get_their_index_seed_data_and_own_output_folder(api):
    alice = api.user("alice")
    data = api.dataset(alice, {"topol.tpr": b"tpr", "params/run.mdp": b"mdp"})
    command = ["gmx", "mdrun", "-s", "/work/in/data/topol.tpr", "-cpi", "/work/in/checkpoints/md.cpt"]
    job = run(api, alice, image=f"{GROMACS}:2024.3", command=command, input_dataset_id=data["id"], tasks=3, seed=4)
    assert job.status_code == 201, job.text
    node = api.server(alice, capabilities=("container-batch",), tasks_limit=3)
    api.schedule()
    found = sorted(api.heartbeat(node)["assignments"], key=lambda a: int(a["env"]["XGPU_TASK_INDEX"]))
    assert len(found) == 3
    for index, assignment in enumerate(found):
        assert assignment["image"] == f"{GROMACS}:2024.3" and assignment["command"] == command
        assert assignment["env"]["XGPU_SEED"] == str(task_seed(4, index))
        assert assignment["env"]["XGPU_TASK_COUNT"] == "3"
        assert [i["path"] for i in assignment["inputs"]] == ["/work/in/data/params/run.mdp", "/work/in/data/topol.tpr"]
        assert assignment["outputs"]["prefix"].endswith(f"/datasets/{job.json()['id']}/tasks/{index:05d}/")
        assert assignment["outputs"]["sync_dirs"] == ["checkpoints"] and assignment["network"] is None
    assert len({a["env"]["XGPU_SEED"] for a in found}) == 3


def test_a_retried_replica_resumes_from_its_own_checkpoints(api, storage):
    alice = api.user("alice")
    run(api, alice, tasks=2, gpu=False)
    node = api.server(alice, capabilities=("container-batch",), tasks_limit=2, gpu_memory_mb=0)
    api.schedule()
    first, second = sorted(api.heartbeat(node)["assignments"], key=lambda a: int(a["env"]["XGPU_TASK_INDEX"]))
    storage.put(first["outputs"]["prefix"] + "checkpoints/md.cpt", b"state")
    api.event(node, first["attempt_id"], status="FAILED", error="node rebooted")
    api.schedule()
    (retry,) = api.heartbeat(node, running=[second["attempt_id"]])["assignments"]
    assert retry["env"]["XGPU_TASK_INDEX"] == "0"
    assert [i["path"] for i in retry["inputs"]] == ["/work/in/checkpoints/md.cpt"]


def test_the_replicas_metrics_are_averaged_into_the_result(api, storage):
    alice = api.user("alice")
    job = run(api, alice, tasks=3, gpu=False, name="pi").json()
    node = api.server(alice, capabilities=("container-batch",), tasks_limit=3, gpu_memory_mb=0)
    api.schedule()
    for assignment in api.heartbeat(node)["assignments"]:
        index = int(assignment["env"]["XGPU_TASK_INDEX"])
        if index < 2:  # the third replica reports nothing
            metrics = {"pi": 3.0 + index * 0.2, "samples": 1000}
            storage.put(assignment["outputs"]["prefix"] + "metrics.json", json.dumps(metrics).encode())
        api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    assert result["metrics"] == pytest.approx({"pi": 3.1, "samples": 1000, "replicas": 2})
    made = api.client.get(f"/datasets/{result['dataset_id']}", headers=alice).json()
    assert made["name"] == "pi" and made["file_count"] == 2


def test_mean_metrics_skips_missing_values():
    assert mean_metrics([{"a": 1.0}, {"a": 3.0, "b": 2.0}, {}]) == {"a": 2.0, "b": 2.0, "replicas": 2}
