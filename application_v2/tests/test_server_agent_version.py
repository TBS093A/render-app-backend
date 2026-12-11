"""A node shows which agent build and runner registered it, so a stale agent is visible."""


def _register(api, node, **extra):
    body = {"gpu": [], "cpu": {"cores": 4}, "ram": "8GB", "capabilities": ["batch-inference"], **extra}
    response = api.client.put("/agent/v1/self", json=body, headers=node["agent"])
    assert response.status_code == 200, response.text


def _shown(api, headers, node) -> dict:
    response = api.client.get(f"/servers/{node['id']}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_the_node_shows_the_agent_version_and_runner_it_registered_with(api):
    alice = api.user("alice")
    node = api.server(alice)
    _register(api, node, agent_version="0.5.0", runner="native")
    shown = _shown(api, alice, node)
    assert (shown["agent_version"], shown["agent_runner"]) == ("0.5.0", "native")
    listed = api.client.get("/servers", headers=alice).json()
    items = listed if isinstance(listed, list) else listed["items"]
    assert [s["agent_version"] for s in items if s["id"] == node["id"]] == ["0.5.0"]


def test_an_agent_too_old_to_report_clears_the_previous_version(api):
    alice = api.user("alice")
    node = api.server(alice)
    _register(api, node, agent_version="0.5.0", runner="native")
    _register(api, node)  # an older agent started on the same node
    shown = _shown(api, alice, node)
    assert shown["agent_version"] is None and shown["agent_runner"] is None
