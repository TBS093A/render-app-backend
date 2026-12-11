"""Where installable plugins come from: GitHub repositories named ``xgpu-plugin-*`` (port + adapter).

A plugin repository carries its PLG01 manifest as ``plugin.manifest.json`` at the root. The source
offers the manifest of each repository's latest release (or of its default branch when it has no
release yet); installing registers that manifest in the registry (``registry.register_plugin``).
Only repositories of the configured owners are offered or installable.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol

import requests

MANIFEST_FILE = "plugin.manifest.json"
REPO_PREFIX = "xgpu-plugin-"
_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


class PluginSourceError(Exception):
    """The source could not be read (network, rate limit) or the repository is not offered."""


@dataclass(frozen=True)
class PluginRelease:
    repo: str  # owner/name
    ref: str  # the release tag, or the default branch when the repository has no release
    is_release: bool
    manifest: dict[str, Any]
    url: str  # the repository page


class PluginSource(Protocol):
    def releases(self) -> list[PluginRelease]:
        """The newest installable release of every plugin repository."""

    def release(self, repo: str, ref: str | None = None) -> PluginRelease:
        """One repository at ``ref`` (default: its newest release)."""


class GitHubPluginSource:
    """Lists ``xgpu-plugin-*`` repositories of the given owners through the GitHub REST API."""

    API = "https://api.github.com"

    def __init__(
        self,
        owners: tuple[str, ...],
        *,
        token: str | None = None,
        session: requests.Session | None = None,
        cache_seconds: float = 600,
        timeout: float = 15,
    ):
        self.owners = tuple(owner.lower() for owner in owners)
        self.session = session or requests.Session()
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.cache_seconds = cache_seconds
        self.timeout = timeout
        self._cache: tuple[float, list[PluginRelease]] | None = None
        self._lock = threading.Lock()

    # --- port ---------------------------------------------------------------------------------

    def releases(self) -> list[PluginRelease]:
        with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < self.cache_seconds:
                return list(self._cache[1])
        found: list[PluginRelease] = []
        for owner in self.owners:
            for repo in self._plugin_repos(owner):
                release = self._release(repo["full_name"], None, repo.get("default_branch") or "main", repo)
                if release is not None:
                    found.append(release)
        found.sort(key=lambda r: r.repo.lower())
        with self._lock:
            self._cache = (time.monotonic(), found)
        return list(found)

    def release(self, repo: str, ref: str | None = None) -> PluginRelease:
        self._check_offered(repo)
        info = self._get_json(f"/repos/{repo}")
        release = self._release(info["full_name"], ref, info.get("default_branch") or "main", info)
        if release is None:
            raise PluginSourceError(f"{repo} has no {MANIFEST_FILE} at {ref or 'its latest release'}")
        return release

    # --- GitHub -------------------------------------------------------------------------------

    def _check_offered(self, repo: str) -> None:
        if not _REPO.match(repo or ""):
            raise PluginSourceError(f"not a GitHub repository: {repo!r}")
        owner, name = repo.split("/", 1)
        if owner.lower() not in self.owners or not name.lower().startswith(REPO_PREFIX):
            raise PluginSourceError(f"{repo} is not an offered plugin repository (owners: {', '.join(self.owners)})")

    def _plugin_repos(self, owner: str) -> list[dict[str, Any]]:
        repos = self._get_json(f"/users/{owner}/repos", params={"per_page": 100, "sort": "full_name"})
        return [
            repo
            for repo in repos
            if repo["name"].lower().startswith(REPO_PREFIX) and not repo.get("archived") and not repo.get("disabled")
        ]

    def _release(
        self, repo: str, ref: str | None, default_branch: str, info: dict[str, Any]
    ) -> PluginRelease | None:
        is_release = True
        if ref is None:
            latest = self._get_json(f"/repos/{repo}/releases/latest", missing_ok=True)
            ref = latest["tag_name"] if latest else default_branch
            is_release = latest is not None
        manifest = self._get_json(f"/repos/{repo}/contents/{MANIFEST_FILE}", params={"ref": ref}, raw=True, missing_ok=True)
        if not isinstance(manifest, dict):
            return None
        return PluginRelease(repo=repo, ref=ref, is_release=is_release, manifest=manifest, url=info.get("html_url", ""))

    def _get_json(self, path: str, *, params: dict | None = None, raw: bool = False, missing_ok: bool = False) -> Any:
        headers = dict(self.headers)
        if raw:
            headers["Accept"] = "application/vnd.github.raw+json"
        try:
            response = self.session.get(self.API + path, params=params, headers=headers, timeout=self.timeout)
        except requests.RequestException as exc:
            raise PluginSourceError(f"GitHub unreachable: {exc}") from exc
        if response.status_code == 404 and missing_ok:
            return None
        if response.status_code in (403, 429) and response.headers.get("x-ratelimit-remaining") == "0":
            raise PluginSourceError("GitHub API rate limit reached; set XGPU_GITHUB_TOKEN")
        if response.status_code >= 400:
            raise PluginSourceError(f"GitHub {path} -> {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise PluginSourceError(f"GitHub {path}: not JSON") from exc
