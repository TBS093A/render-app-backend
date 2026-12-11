"""Endpoints, pipelines and sweeps belong to a project; service accounts use the serving API."""

from test_endpoints import MODEL_FILES
from test_tenancy_and_service_accounts import _create_org_and_project


def _sa_headers(api, owner, project_id: int, *scopes: str) -> dict:
    name = "bot-" + "-".join(s.replace(":", "-") for s in scopes)
    sa = api.client.post(
        f"/projects/{project_id}/service-accounts", json={"name": name, "description": "ci"}, headers=owner
    )
    assert sa.status_code == 201, sa.text
    tok = api.client.post(
        f"/projects/{project_id}/service-accounts/{sa.json()['id']}/tokens",
        json={"name": "bot", "scopes": list(scopes), "ttl_seconds": 3600},
        headers=owner,
    )
    assert tok.status_code == 201, tok.text
    return {"Authorization": f"Bearer {tok.json()['token']}"}


def _endpoint_body(api, headers, **extra) -> dict:
    model = api.ai_model(headers, MODEL_FILES)
    params = {"ai_model_id": model["id"], "task": "text-generation", "device": "CPU"}
    return {"name": "chat", "params": params, **extra}


def test_project_endpoint_is_shared_with_members_and_its_replicas_bill_the_project(api):
    alice = api.user("alice")
    bob = api.user("bob")
    _org, proj = _create_org_and_project(api, alice, "acme", "serving")

    created = api.client.post("/endpoints", json=_endpoint_body(api, alice, project_id=proj["id"]), headers=alice)
    assert created.status_code == 201, created.text
    endpoint = created.json()
    assert endpoint["project_id"] == proj["id"]

    # bob is no member: the endpoint and its project are invisible to him
    assert api.client.get(f"/endpoints/{endpoint['id']}", headers=bob).status_code in (403, 404)
    assert api.client.post("/endpoints", json=_endpoint_body(api, bob, project_id=proj["id"]), headers=bob).status_code == 403

    # a request starts a replica job that carries the endpoint's project
    body = {"input": {"prompt": "hi"}, "wait_seconds": 0}
    assert api.client.post(f"/endpoints/{endpoint['id']}/invoke", json=body, headers=alice).status_code == 202
    api.schedule()
    replicas = api.client.get(f"/endpoints/{endpoint['id']}", headers=alice).json()["replicas"]
    assert replicas
    assert api.job(alice, replicas[0])["project_id"] == proj["id"]


def test_service_account_calls_chat_completions_but_cannot_manage_endpoints(api):
    alice = api.user("alice")
    _org, proj = _create_org_and_project(api, alice, "acme", "serving")
    endpoint = api.client.post(
        "/endpoints", json=_endpoint_body(api, alice, project_id=proj["id"]), headers=alice
    ).json()

    invoker = _sa_headers(api, alice, proj["id"], "inference:invoke")
    chat = {"model": endpoint["id"], "messages": [{"role": "user", "content": "hi"}], "wait_seconds": 0}
    response = api.client.post("/v1/chat/completions", json=chat, headers=invoker)
    assert response.status_code != 403, response.text  # accepted (pending: no replica answered yet)
    assert api.client.get(f"/endpoints/{endpoint['id']}", headers=invoker).status_code == 200

    # no endpoints:manage scope: no create / delete
    assert api.client.post("/endpoints", json=_endpoint_body(api, alice), headers=invoker).status_code == 403
    assert api.client.delete(f"/endpoints/{endpoint['id']}", headers=invoker).status_code == 403

    # a project-pinned credential never sees personal endpoints
    personal = api.client.post("/endpoints", json=_endpoint_body(api, alice), headers=alice).json()
    assert personal["project_id"] is None
    assert api.client.get(f"/endpoints/{personal['id']}", headers=invoker).status_code in (403, 404)

    # with endpoints:manage the service account creates endpoints in its own project only
    manager = _sa_headers(api, alice, proj["id"], "endpoints:manage")
    own = api.client.post("/endpoints", json=_endpoint_body(api, alice), headers=manager)
    assert own.status_code == 201, own.text
    assert own.json()["project_id"] == proj["id"]


def test_pipelines_and_sweeps_carry_the_project_to_their_jobs(api):
    alice = api.user("alice")
    _org, proj = _create_org_and_project(api, alice, "acme", "batch")
    created = api.client.post(
        "/3d/models",
        json={"name": "cube", "extension": "blend", "size": "1.0", "project_id": proj["id"]},
        headers=alice,
    )
    assert created.status_code == 200, created.text
    model = created.json()
    api.storage.put(model["path"], b"blend-bytes")
    render = {"model_id": model["id"], "frame_start": 1, "frame_end": 2, "frames_per_task": 2}
    step = {"workload_type": "blender-render", "params": render}

    pipeline = api.client.post("/pipelines", json={"steps": [step], "project_id": proj["id"]}, headers=alice)
    assert pipeline.status_code == 201, pipeline.text
    first = pipeline.json()["steps"][0]["job"]
    assert pipeline.json()["project_id"] == proj["id"]
    assert api.job(alice, first["id"])["project_id"] == proj["id"]

    sweep = api.client.post(
        "/sweeps",
        json={
            "workload_type": "blender-render",
            "params": render,
            "trials": [{"samples": 8}],
            "project_id": proj["id"],
        },
        headers=alice,
    )
    assert sweep.status_code == 201, sweep.text
    assert sweep.json()["project_id"] == proj["id"]
    trial_job = sweep.json()["trials"][0]["job"]
    assert api.job(alice, trial_job["id"])["project_id"] == proj["id"]

    reader = _sa_headers(api, alice, proj["id"], "jobs:read")
    listed = api.client.get("/pipelines", headers=reader)
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()["items"]] == [pipeline.json()["id"]]
