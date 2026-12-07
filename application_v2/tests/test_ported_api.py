"""Smoke tests for the endpoints moved from the old main.py (auth, users, catalog, servers, groups)."""


def test_register_login_me_logout(api):
    headers = api.user("alice")
    me = api.client.get("/users/me", headers=headers)
    assert me.status_code == 200 and me.json()["login"] == "alice" and me.json()["role"] == "USER"

    assert api.client.post("/register", json={"login": "alice", "email": "x@x", "password": "p"}).status_code == 400
    assert api.client.post("/token", data={"username": "alice", "password": "wrong"}).status_code == 401

    assert api.client.post("/logout", headers=headers).status_code == 200
    assert api.client.get("/users/me", headers=headers).status_code == 401
    assert api.client.get("/users/me").status_code == 401


def test_super_admin_is_bootstrapped_and_can_list_users(api):
    root = api.login("root", "root-password")
    api.user("alice")
    users = api.client.get("/admin/users", headers=root)
    assert users.status_code == 200
    assert {u["login"] for u in users.json()} == {"root", "alice"}
    alice = api.login("alice", "secret-password")
    assert api.client.get("/admin/users", headers=alice).status_code == 403


def test_profile_update_and_account_delete(api):
    headers = api.user("alice")
    response = api.client.put(
        "/user/profile",
        json={"email": "new@example.com", "current_password": "secret-password", "new_password": "next-password"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    headers = api.login("alice", "next-password")
    api.blend_model(headers)
    response = api.client.request("DELETE", "/user/delete", json={"password": "DELETE"}, headers=headers)
    assert response.status_code == 200, response.text


def test_three_d_model_crud_and_ownership(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice, name="robot")
    # storage keys depend on the id, not the name, so renames never move files
    assert model["path"] == f"{model['user_id']}/3d_models/{model['id']}/1.0.blend"

    assert api.client.get(f"/3d/models/{model['id']}", headers=bob).status_code == 403
    assert api.client.get("/3d/models", headers=bob).json()["total_count"] == 0

    renamed = api.client.put(f"/3d/models/{model['id']}", json={"name": "robot-v2"}, headers=alice).json()
    assert renamed["name"] == "robot-v2" and renamed["path"] == model["path"]
    assert api.client.put(f"/3d/models/{model['id']}", json={"name": "x"}, headers=bob).status_code == 403
    assert api.client.delete(f"/3d/models/{model['id']}", headers=bob).status_code == 403
    assert api.client.delete(f"/3d/models/{model['id']}", headers=alice).status_code == 200


def test_renders_are_readable_by_users(api):
    # Old middleware demanded a *server* token on every /3d/renders path.
    alice = api.user("alice")
    response = api.client.get("/3d/renders", headers=alice)
    assert response.status_code == 200 and response.json()["total_count"] == 0


def test_group_shared_server_is_visible_to_members(api):
    alice = api.user("alice")
    bob = api.user("bob")
    created = api.client.post(
        "/servers", json={"name": "gpu", "type": "RENDER", "description": "d", "is_shared": True}, headers=alice
    ).json()
    assert api.client.get(f"/servers/{created['id']}", headers=bob).status_code == 403
    group = api.client.post("/groups", json={"name": "team", "description": "d"}, headers=alice).json()
    assert api.add_member(alice, group["id"], bob).status_code == 200
    assert api.client.post(f"/groups/{group['id']}/servers/{created['id']}", headers=alice).status_code == 200

    assert api.client.get(f"/servers/{created['id']}", headers=bob).status_code == 200
    assert api.client.get("/servers", headers=bob).json()["total_count"] == 1
    # members may read, but only the owner changes the server
    assert api.client.put(f"/servers/{created['id']}", json={"name": "x"}, headers=bob).status_code == 403


def test_group_visible_to_its_admin_and_members(api):
    alice = api.user("alice")
    bob = api.user("bob")
    group = api.client.post("/groups", json={"name": "team", "description": "d"}, headers=alice)
    assert group.status_code == 200, group.text
    group_id = group.json()["id"]
    # an admin without members must still see the group
    assert api.client.get("/groups", headers=alice).json()["total_count"] == 1
    assert api.client.get("/groups", headers=bob).json()["total_count"] == 0

    assert api.add_member(alice, group_id, bob).status_code == 200
    assert api.client.get("/groups", headers=bob).json()["total_count"] == 1

    model = api.blend_model(alice)
    assert api.client.post(f"/groups/{group_id}/3d-models/{model['id']}", headers=alice).status_code == 200
    assert api.client.get(f"/3d/models/{model['id']}", headers=bob).status_code == 200
    assert api.client.get("/3d/models", headers=bob).json()["total_count"] == 1


def test_group_member_can_render_a_shared_model_and_job_can_join_group(api):
    alice = api.user("alice")
    bob = api.user("bob")
    group_id = api.client.post("/groups", json={"name": "team", "description": "d"}, headers=alice).json()["id"]
    assert api.add_member(alice, group_id, bob).status_code == 200
    model = api.blend_model(alice)
    api.client.post(f"/groups/{group_id}/3d-models/{model['id']}", headers=alice)

    job = api.render_job(bob, model["id"])
    assert api.client.post(f"/groups/{group_id}/jobs/{job['id']}", headers=bob).status_code == 200
    assert api.client.get(f"/jobs/{job['id']}", headers=alice).status_code == 200


def test_metrics_and_openapi(api):
    assert api.client.get("/metrics").status_code == 200
    assert "xgpu_scheduler_passes_total" in api.client.get("/metrics").text
    assert api.client.get("/openapi.json").status_code == 200
    workloads = api.client.get("/workloads", headers=api.user("alice")).json()
    assert [w["name"] for w in workloads] == [
        "blender-render",
        "gltf-preview",
        "blender-synthetic",
        "video-encode",
        "batch-inference",
        "image-generation",
        "lora-finetune",
        "pytorch-ddp",
        "container-batch",
        "ci-runner",
        "photogrammetry",
    ]
