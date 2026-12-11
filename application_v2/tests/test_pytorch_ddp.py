"""pytorch-ddp: a gang of torchrun ranks on one site, code and data from datasets, checkpoints."""

import json

import pytest

from xgpu.workloads.pytorch_ddp import PytorchDdp, master_port

CODE = {"train.py": b"print('train')", "lib/model.py": b"", ".git/HEAD": b"ref"}


def train(api, headers, code, **params):
    body = {"workload_type": "pytorch-ddp", "params": {"code_dataset_id": code["id"], **params}}
    return api.client.post("/jobs", json=body, headers=headers)


def nodes(api, headers, count, *, address=True, site="lab", gpu_count: int = 1):
    return [
        api.server(
            headers,
            name=f"gpu{i}",
            site=site,
            capabilities=("pytorch-ddp",),
            gpu_count=gpu_count,
            address=f"10.8.0.{i + 1}" if address else None,
        )
        for i in range(count)
    ]


def assignments(api, servers):
    found = [assignment for server in servers for assignment in api.heartbeat(server)["assignments"]]
    return sorted(found, key=lambda assignment: assignment["rank"])


@pytest.mark.parametrize(
    ("params", "error"),
    [
        ({"entrypoint": "../x.py"}, "plain names"),
        ({"entrypoint": "run.sh"}, "plain names"),
        ({"entrypoint": "missing.py"}, "has no missing.py"),
        ({"nodes": 0}, "greater than or equal"),
        ({"args": ["x" * 9_000, "y" * 9_000]}, "KiB of arguments"),
    ],
)
def test_invalid_params_are_rejected(api, params, error):
    alice = api.user("alice")
    response = train(api, alice, api.dataset(alice, CODE), **params)
    assert response.status_code == 422 and error in response.text


def test_ranks_start_together_with_the_master_address_of_rank_0(api):
    alice = api.user("alice")
    data = api.dataset(alice, {"shard0.bin": b"0", "shard1.bin": b"1"}, name="tokens")
    code = api.dataset(alice, CODE)
    job = train(
        api, alice, code, data_dataset_id=data["id"], nodes=2, gpus_per_node=4, max_restarts=2, args=["--lr", "3e-4"]
    )
    assert job.status_code == 201, job.text
    job_id = job.json()["id"]

    lone = nodes(api, alice, 2, address=False, gpu_count=4)  # no overlay address: cannot be in a gang
    assert api.schedule().assigned == 0
    servers = nodes(api, alice, 2, gpu_count=4)
    assert api.schedule().assigned == 2
    assert all(not api.heartbeat(server)["assignments"] for server in lone)

    first, second = assignments(api, servers)
    assert (first["rank"], second["rank"], first["group_size"]) == (0, 1, 2)
    port = master_port(job_id)
    for rank, assignment in enumerate((first, second)):
        assert assignment["command"] == [
            "torchrun",
            "--nnodes=2",
            "--nproc_per_node=4",
            "--rdzv-backend=c10d",
            f"--rdzv-endpoint=10.8.0.1:{port}",
            f"--rdzv-id={job_id}",
            "--max-restarts=2",
            "/work/in/code/train.py",
            "--lr",
            "3e-4",
        ]
        assert assignment["network"] == {"mode": "site", "ports": [port]}
        assert assignment["env"]["XGPU_RESUME_DIR"] == "/work/in/checkpoints"
        assert assignment["env"]["XGPU_NODE_RANK"] == str(rank)
    # the code keeps its names (hidden folders left out), the data too
    assert [i["path"] for i in first["inputs"]] == [
        "/work/in/code/lib/model.py",
        "/work/in/code/train.py",
        "/work/in/data/shard0.bin",
        "/work/in/data/shard1.bin",
    ]
    # rank 0 writes the output and syncs its checkpoints while running; the others write apart
    assert first["outputs"]["sync_dirs"] == ["checkpoints"]
    assert first["outputs"]["prefix"].endswith(f"/datasets/{job_id}/")
    assert second["outputs"]["prefix"].endswith(f"/datasets/{job_id}/ranks/1/attempts/{second['attempt_id']}/") and "sync_dirs" not in second["outputs"]


def test_a_single_node_keeps_the_sandbox_without_network(api):
    alice = api.user("alice")
    train(api, alice, api.dataset(alice, CODE), nodes=1)
    (server,) = nodes(api, alice, 1, address=False)
    api.schedule()
    (assignment,) = api.heartbeat(server)["assignments"]
    assert assignment["network"] is None
    assert any(arg.startswith("--rdzv-endpoint=127.0.0.1:") for arg in assignment["command"])


def test_a_restarted_gang_resumes_from_the_uploaded_checkpoints(api, storage):
    alice = api.user("alice")
    train(api, alice, api.dataset(alice, CODE), nodes=2)
    servers = nodes(api, alice, 2)
    api.schedule()
    first, second = assignments(api, servers)
    assert not any(i["path"].startswith("/work/in/checkpoints/") for i in first["inputs"])

    prefix = first["outputs"]["prefix"]
    storage.put(prefix + "checkpoints/step_100.pt", b"state")
    api.event(servers[1], second["attempt_id"], status="FAILED", error="NCCL timeout")
    api.schedule()
    again = assignments(api, servers)
    assert len(again) == 2
    for assignment in again:
        checkpoint = prefix + "checkpoints/step_100.pt"
        resume = {"url": storage.presign_get(checkpoint), "path": "/work/in/checkpoints/step_100.pt"}
        assert resume in assignment["inputs"]


def test_the_output_of_rank_0_is_a_dataset_with_the_metrics_as_the_result(api, storage):
    alice = api.user("alice")
    job = train(api, alice, api.dataset(alice, CODE), nodes=2, name="run 1").json()
    servers = nodes(api, alice, 2)
    api.schedule()
    first, second = assignments(api, servers)
    prefix = first["outputs"]["prefix"]
    storage.put(prefix + "model.pt", b"weights")
    storage.put(prefix + "metrics.json", json.dumps({"eval_loss": 0.75, "epoch": 3}).encode())
    for server, assignment in zip(servers, (first, second), strict=True):
        api.event(server, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    assert result["metrics"] == {"eval_loss": 0.75, "epoch": 3} and result["files"] == 2
    made = api.client.get(f"/datasets/{result['dataset_id']}", headers=alice).json()
    assert made["name"] == "run 1" and made["sealed_at"]


def test_training_is_not_verified_by_a_rerun():
    assert PytorchDdp().check_spec(None, {"node": 0}, None) is None
