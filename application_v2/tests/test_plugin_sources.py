"""Plugins offered from GitHub (xgpu-plugin-* repositories) and installed from their manifest."""

from __future__ import annotations

import pytest

from xgpu.plugins.sources import GitHubPluginSource, PluginRelease, PluginSourceError


def _manifest(version: str = "1.0.0") -> dict:
    return {
        "schema_version": "1",
        "id": "xgpu-echo",
        "name": "Echo",
        "version": version,
        "kind": "integration",
        "core_api_range": ">=2.0.0,<3.0.0",
        "tool_namespace": "echo",
        "scopes": ["echo:read"],
        "capabilities": [{"name": "echo.read", "version": "1.0.0", "required_scopes": ["echo:read"]}],
        "operations": [
            {
                "name": "echo.say",
                "summary": "Echo the input",
                "mode": "sync",
                "mutating": False,
                "required_scopes": ["echo:read"],
                "input_schema": {"type": "object"},
            }
        ],
    }


# --- the GitHub adapter -------------------------------------------------------------------------


class _Response:
    def __init__(self, status: int, body=None, headers: dict | None = None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        return self._body


class _GitHub:
    """A fake requests.Session answering the few GitHub REST calls the adapter makes."""

    def __init__(self, routes: dict):
        self.routes, self.calls = routes, []

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.removeprefix(GitHubPluginSource.API)
        key = path + (f"@{params['ref']}" if params and "ref" in params else "")
        self.calls.append((key, headers))
        return self.routes.get(key, _Response(404))


REPOS = [
    {"full_name": "acme/xgpu-plugin-echo", "name": "xgpu-plugin-echo", "default_branch": "main", "html_url": "https://github.com/acme/xgpu-plugin-echo"},
    {"full_name": "acme/xgpu-plugin-draft", "name": "xgpu-plugin-draft", "default_branch": "dev", "html_url": "u"},
    {"full_name": "acme/xgpu-plugin-nomanifest", "name": "xgpu-plugin-nomanifest", "default_branch": "main", "html_url": "u"},
    {"full_name": "acme/xgpu-plugin-old", "name": "xgpu-plugin-old", "archived": True, "html_url": "u"},
    {"full_name": "acme/website", "name": "website", "default_branch": "main", "html_url": "u"},
]


def _github() -> _GitHub:
    return _GitHub(
        {
            "/users/acme/repos": _Response(200, REPOS),
            "/repos/acme/xgpu-plugin-echo": _Response(200, REPOS[0]),
            "/repos/acme/xgpu-plugin-echo/releases/latest": _Response(200, {"tag_name": "v1.2.0"}),
            "/repos/acme/xgpu-plugin-echo/contents/plugin.manifest.json@v1.2.0": _Response(200, _manifest("1.2.0")),
            "/repos/acme/xgpu-plugin-echo/contents/plugin.manifest.json@v1.0.0": _Response(200, _manifest("1.0.0")),
            "/repos/acme/xgpu-plugin-draft/contents/plugin.manifest.json@dev": _Response(200, {**_manifest(), "id": "xgpu-draft"}),
            "/repos/acme/xgpu-plugin-nomanifest/releases/latest": _Response(200, {"tag_name": "v0.1.0"}),
        }
    )


def test_github_offers_plugin_repositories_with_a_manifest_at_their_latest_release_or_branch():
    github = _github()
    source = GitHubPluginSource(("ACME",), token="t0ken", session=github)
    releases = source.releases()
    assert [(r.repo, r.ref, r.is_release) for r in releases] == [
        ("acme/xgpu-plugin-draft", "dev", False),
        ("acme/xgpu-plugin-echo", "v1.2.0", True),
    ]
    assert releases[1].manifest["version"] == "1.2.0"
    assert all(headers["Authorization"] == "Bearer t0ken" for _, headers in github.calls)
    calls = len(github.calls)
    source.releases()
    assert len(github.calls) == calls  # cached


def test_github_installs_only_offered_repositories_at_a_chosen_ref():
    source = GitHubPluginSource(("acme",), session=_github())
    assert source.release("acme/xgpu-plugin-echo", "v1.0.0").manifest["version"] == "1.0.0"
    for repo in ("other/xgpu-plugin-echo", "acme/website", "acme/../x", ""):
        with pytest.raises(PluginSourceError):
            source.release(repo)
    with pytest.raises(PluginSourceError, match="no plugin.manifest.json"):
        source.release("acme/xgpu-plugin-echo", "v9.9.9")


def test_github_rate_limit_is_reported_with_the_fix():
    github = _GitHub({"/users/acme/repos": _Response(403, {}, {"x-ratelimit-remaining": "0"})})
    with pytest.raises(PluginSourceError, match="XGPU_GITHUB_TOKEN"):
        GitHubPluginSource(("acme",), session=github).releases()


# --- the API ------------------------------------------------------------------------------------


class _Source:
    def __init__(self, releases: list[PluginRelease], error: Exception | None = None):
        self._releases, self.error = releases, error

    def releases(self):
        if self.error:
            raise self.error
        return self._releases

    def release(self, repo, ref=None):
        for release in self._releases:
            if release.repo == repo and ref in (None, release.ref):
                return release
        raise PluginSourceError(f"{repo} is not offered")


def _release(version: str, ref: str | None = None) -> PluginRelease:
    return PluginRelease(
        "acme/xgpu-plugin-echo", ref or f"v{version}", True, _manifest(version), "https://github.com/acme/xgpu-plugin-echo"
    )


def test_admin_sees_github_plugins_installs_one_and_sees_an_update(api):
    source = _Source([_release("1.0.0")])
    api.client.app.state.plugin_source = source
    root = api.login("root", "root-password")

    listed = api.client.get("/plugins/available", headers=root)
    assert listed.status_code == 200, listed.text
    [entry] = listed.json()["items"]
    assert entry["plugin_id"] == "xgpu-echo" and entry["installed_version"] is None and not entry["update_available"]

    installed = api.client.post(
        "/plugins/install", json={"repo": "acme/xgpu-plugin-echo", "base_url": "http://echo:8000"}, headers=root
    )
    assert installed.status_code == 201, installed.text
    assert installed.json()["version"] == "1.0.0" and installed.json()["base_url"] == "http://echo:8000"
    assert [p["plugin_id"] for p in api.client.get("/plugins", headers=root).json()["items"]] == ["xgpu-echo"]

    source._releases = [_release("1.1.0")]
    [entry] = api.client.get("/plugins/available", headers=root).json()["items"]
    assert entry["installed_version"] == "1.0.0" and entry["update_available"]
    upgraded = api.client.post("/plugins/install", json={"repo": "acme/xgpu-plugin-echo"}, headers=root)
    assert upgraded.status_code == 201 and upgraded.json()["version"] == "1.1.0"


def test_a_new_release_with_the_same_contract_version_is_an_update(api):
    """Plugin releases keep the manifest (contract) version; the release tag tells them apart."""
    source = _Source([_release("1.0.0", ref="v0.4.1")])
    api.client.app.state.plugin_source = source
    root = api.login("root", "root-password")

    installed = api.client.post("/plugins/install", json={"repo": "acme/xgpu-plugin-echo"}, headers=root)
    assert installed.status_code == 201, installed.text
    assert (installed.json()["source_repo"], installed.json()["source_ref"]) == ("acme/xgpu-plugin-echo", "v0.4.1")
    [entry] = api.client.get("/plugins/available", headers=root).json()["items"]
    assert entry["installed_ref"] == "v0.4.1" and not entry["update_available"]

    source._releases = [_release("1.0.0", ref="v0.4.2")]
    [entry] = api.client.get("/plugins/available", headers=root).json()["items"]
    assert entry["installed_version"] == entry["version"] == "1.0.0" and entry["update_available"]
    upgraded = api.client.post("/plugins/install", json={"repo": "acme/xgpu-plugin-echo"}, headers=root)
    assert upgraded.json()["source_ref"] == "v0.4.2"
    assert not api.client.get("/plugins/available", headers=root).json()["items"][0]["update_available"]


def test_a_hand_registered_plugin_is_compared_by_version_only(api):
    root = api.login("root", "root-password")
    registered = api.client.post("/plugins/register", json={"manifest": _manifest("1.0.0")}, headers=root)
    assert registered.status_code == 201, registered.text
    assert registered.json()["source_ref"] is None

    api.client.app.state.plugin_source = _Source([_release("1.0.0", ref="v0.9.0")])
    [entry] = api.client.get("/plugins/available", headers=root).json()["items"]
    assert entry["installed_ref"] is None and not entry["update_available"]


def test_plugin_install_is_admin_only_and_reports_source_errors(api):
    api.client.app.state.plugin_source = _Source([], PluginSourceError("GitHub unreachable"))
    alice = api.user("alice")
    assert api.client.get("/plugins/available", headers=alice).status_code == 403
    assert api.client.post("/plugins/install", json={"repo": "acme/xgpu-plugin-echo"}, headers=alice).status_code == 403
    # a signed-in user carries "*": that must not count as plugins:admin (registry was open to all)
    assert api.client.post("/plugins/register", json={"manifest": _manifest()}, headers=alice).status_code == 403
    root = api.login("root", "root-password")
    failed = api.client.get("/plugins/available", headers=root)
    assert failed.status_code == 502 and "unreachable" in failed.json()["detail"]
    missing = api.client.post("/plugins/install", json={"repo": "acme/xgpu-plugin-echo"}, headers=root)
    assert missing.status_code == 422
