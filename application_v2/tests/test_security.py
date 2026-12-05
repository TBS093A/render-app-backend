"""Stage 3 hardening: hashed credentials, presigned storage only, idempotent job submission."""

from sqlalchemy import text

from xgpu.auth.tokens import hash_token
from xgpu.catalog.api import next_version
from xgpu.db import get_engine


def _scalar(sql: str, **params):
    with get_engine().connect() as conn:
        return conn.execute(text(sql), params).scalar()


def _create_server(api, headers) -> dict:
    response = api.client.post("/servers", json={"name": "gpu", "type": "RENDER", "description": "d"}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# --- credentials ---------------------------------------------------------------------------------


def test_server_token_is_shown_once_and_stored_hashed(api):
    alice = api.user("alice")
    server = _create_server(api, alice)
    token = server["token"]

    assert "token" not in api.client.get(f"/servers/{server['id']}", headers=alice).json()
    assert "token" not in api.client.get("/servers", headers=alice).json()["items"][0]
    stored = _scalar("SELECT token_hash FROM servers WHERE id = :id", id=server["id"])
    assert stored == hash_token(token) and token not in stored

    agent = {"Authorization": f"Bearer {token}"}
    assert api.client.post("/agent/v1/heartbeat", json={}, headers=agent).status_code == 200


def test_rotating_a_server_token_revokes_the_old_one(api):
    alice = api.user("alice")
    bob = api.user("bob")
    server = _create_server(api, alice)

    assert api.client.post(f"/servers/{server['id']}/token", headers=bob).status_code == 403
    rotated = api.client.post(f"/servers/{server['id']}/token", headers=alice)
    assert rotated.status_code == 200
    new_token = rotated.json()["token"]
    assert new_token != server["token"]

    old = {"Authorization": f"Bearer {server['token']}"}
    new = {"Authorization": f"Bearer {new_token}"}
    assert api.client.post("/agent/v1/heartbeat", json={}, headers=old).status_code == 401
    assert api.client.post("/agent/v1/heartbeat", json={}, headers=new).status_code == 200


def test_user_sessions_are_stored_hashed_and_revoked_on_logout(api):
    alice = api.user("alice")
    token = alice["Authorization"].removeprefix("Bearer ")
    assert _scalar("SELECT count(*) FROM tokens WHERE token_hash = :h", h=hash_token(token)) == 1
    assert _scalar("SELECT count(*) FROM tokens WHERE token_hash = :t", t=token) == 0

    assert api.client.post("/logout", headers=alice).status_code == 200
    assert _scalar("SELECT count(*) FROM tokens WHERE token_hash = :h", h=hash_token(token)) == 0


def test_admin_user_listing_does_not_expose_password_hashes(api):
    root = api.login("root", "root-password")
    api.user("alice")
    users = api.client.get("/admin/users", headers=root).json()
    assert users and all("password" not in user for user in users)


# --- storage: presigned URLs only ------------------------------------------------------------------


def test_three_d_model_upload_and_download_are_presigned(api):
    alice = api.user("alice")
    created = api.client.post("/3d/models", json={"name": "robot", "extension": "blend", "size": "3"}, headers=alice)
    model = created.json()
    assert model["upload_url"].startswith("http://storage.invalid/xgpu/" + model["path"])
    assert "access_key" not in model and "secret_key" not in model

    detail = api.client.get(f"/3d/models/{model['id']}", headers=alice).json()
    assert detail["download_url"].endswith(model["path"] + "?signature=fake")
    assert detail["upload_url"] is None


def test_new_model_version_is_a_new_row_with_its_own_file(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    assert api.client.post(f"/3d/models/{model['id']}/versions", json={}, headers=bob).status_code == 403

    version = api.client.post(f"/3d/models/{model['id']}/versions", json={}, headers=alice).json()
    assert version["id"] != model["id"] and version["version"] == "1.1"
    assert version["path"] == f"{model['user_id']}/3d_models/{version['id']}/1.1.blend"
    assert version["upload_url"]


def test_next_version_counts_minor_versions():
    assert next_version("1.0") == "1.1"
    assert next_version("1.9") == "1.10"
    assert next_version("2") == "2.1"


def test_deleting_a_model_removes_its_files_but_keeps_renders(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    with get_engine().begin() as conn:
        render_id = conn.execute(
            text("INSERT INTO three_d_renders (user_id, model_id, name, path) VALUES (:u, :m, 'r', 'p/') RETURNING id"),
            {"u": model["user_id"], "m": model["id"]},
        ).scalar()
    assert api.storage.list(model["path"]) == [model["path"]]

    assert api.client.delete(f"/3d/models/{model['id']}", headers=alice).status_code == 200
    assert api.storage.list(model["path"]) == []
    render = api.client.get(f"/3d/renders/{render_id}", headers=alice).json()
    assert render["model_id"] is None


def test_render_lists_its_frames_with_download_urls(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    with get_engine().begin() as conn:
        render_id = conn.execute(
            text("INSERT INTO three_d_renders (user_id, model_id, name, path) VALUES (:u, :m, 'r', :p) RETURNING id"),
            {"u": model["user_id"], "m": model["id"], "p": "2/renders/job/"},
        ).scalar()
    api.storage.put("2/renders/job/frame_0002.png")
    api.storage.put("2/renders/job/frame_0001.png")

    render = api.client.get(f"/3d/renders/{render_id}", headers=alice).json()
    assert [f["key"] for f in render["files"]] == ["2/renders/job/frame_0001.png", "2/renders/job/frame_0002.png"]
    assert render["files"][0]["url"].endswith("frame_0001.png?signature=fake")
    assert api.client.get(f"/3d/renders/{render_id}", headers=bob).status_code == 403

    assert api.client.delete(f"/3d/renders/{render_id}", headers=alice).status_code == 200
    assert api.storage.list("2/renders/job/") == []


def test_public_ai_models_are_readable_by_everyone_but_writable_by_the_owner(api):
    alice = api.user("alice")
    bob = api.user("bob")
    private = api.client.post("/ai/models", json={"name": "secret"}, headers=alice).json()
    public = api.client.post("/ai/models", json={"name": "llama-lora", "is_public": True}, headers=alice).json()
    assert public["path"] == f"{public['user_id']}/ai_models/{public['id']}/"
    assert public["upload"]["fields"]["key"].startswith(public["path"])

    assert api.client.get(f"/ai/models/{private['id']}", headers=bob).status_code == 403
    seen = api.client.get(f"/ai/models/{public['id']}", headers=bob)
    assert seen.status_code == 200 and seen.json()["upload"] is None
    assert [m["id"] for m in api.client.get("/ai/models", headers=bob).json()["items"]] == [public["id"]]
    assert api.client.put(f"/ai/models/{public['id']}", json={"name": "x"}, headers=bob).status_code == 403
    assert api.client.delete(f"/ai/models/{public['id']}", headers=bob).status_code == 403


# --- idempotent job submission ---------------------------------------------------------------------


def test_job_submission_with_the_same_idempotency_key_returns_the_first_job(api):
    alice = api.user("alice")
    bob = api.user("bob")
    model = api.blend_model(alice)
    body = {"workload_type": "blender-render", "params": {"model_id": model["id"]}}

    first = api.client.post("/jobs", json=body, headers={**alice, "Idempotency-Key": "k-1"})
    retry = api.client.post("/jobs", json=body, headers={**alice, "Idempotency-Key": "k-1"})
    other = api.client.post("/jobs", json=body, headers={**alice, "Idempotency-Key": "k-2"})
    assert first.status_code == 201 and retry.status_code == 200 and other.status_code == 201
    assert retry.json()["id"] == first.json()["id"] != other.json()["id"]
    assert api.client.get("/jobs", headers=alice).json()["total_count"] == 2

    # keys are scoped per user
    bob_model = api.blend_model(bob)
    bob_body = {"workload_type": "blender-render", "params": {"model_id": bob_model["id"]}}
    assert api.client.post("/jobs", json=bob_body, headers={**bob, "Idempotency-Key": "k-1"}).status_code == 201


# --- sharing through groups ------------------------------------------------------------------------


def test_sharing_routes_reject_duplicates_and_unknown_links(api):
    alice = api.user("alice")
    model = api.blend_model(alice)
    group = api.client.post("/groups", json={"name": "team", "description": "d"}, headers=alice).json()
    path = f"/groups/{group['id']}/3d-models/{model['id']}"

    assert api.client.delete(path, headers=alice).status_code == 404
    assert api.client.post(path, headers=alice).status_code == 200
    assert api.client.post(path, headers=alice).status_code == 400
    assert api.client.delete(path, headers=alice).status_code == 200
    assert api.client.post(f"/groups/{group['id']}/3d-models/999", headers=alice).status_code == 404
    assert api.client.post(f"/groups/999/3d-models/{model['id']}", headers=alice).status_code == 404
