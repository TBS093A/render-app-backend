#!/usr/bin/env python3
"""Event-driven CI & Codex Review callback/watcher for coding agents (Claude Code Opus & Gemini CLI).

Design goals (Clean Architecture & DRY):
- End the agent turn immediately after ``git push``; resume the exact session ONLY when CI fails
  OR Codex Review reports unresolved findings at/above the configured severity threshold.
- Provider-agnostic ``AgentResumeAdapter`` supporting both Claude Code CLI (``claude --resume`` with
  configurable ``--model``, e.g. ``opus`` or ``claude-opus-5-5``) and Gemini CLI (``gemini --resume``).
- Stale-SHA, configured-run-ID, and local-HEAD guardrails so superseded, unrelated, or cancelled
  runs never corrupt a newer branch.
- Atomic ``O_CREAT|O_EXCL`` callback claim deduplication + per-worktree active lock so duplicate
  deliveries or overlapping job/run webhooks never consume extra retry budget or run two agents
  concurrently in the same directory.
- Supports both full-gate completion (default, batching all failures) and ``--fast-fail`` (wakes on
  the first failed job such as ``lint`` or ``tests (pytest)`` while slower jobs still run).
- Reuses XGPU's ``pre-merge-gate-results`` (``gate-results.json``) artifact, bounded
  ``gh run view --log-failed`` output, and structured ``chatgpt-codex-connector[bot]`` review
  findings (``<!-- codex-review-state:v1 ... -->`` & ``<!-- codex-code-review-finding:v1 -->``).
- Works zero-server via ``watch --detach``, via ``handle-event`` for GitHub webhooks, and via
  ``check-codex`` as a standalone Codex review gate.

Zero external dependencies (Python 3.11+ stdlib + ``gh`` / ``git`` CLIs).
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Protocol

DEFAULT_STATE_DIR = ".xgpu-ci-watcher"
DEFAULT_MAX_LOG_LINES = 160
DEFAULT_MAX_LOG_CHARS = 12_000
DEFAULT_POLL_INTERVAL_SECONDS = 15
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_CODEX_MIN_SEVERITY = "P2"
DEFAULT_CODEX_WAIT_SECONDS = 300
MERGED_GATE_ARTIFACT = "pre-merge-gate-results"

CODEX_BOT_LOGINS = frozenset({"chatgpt-codex-connector[bot]", "codex[bot]"})
_CODEX_STATE_RE = re.compile(r"<!--\s*codex-review-state:v1\s+(\{.*?\})\s*-->", re.DOTALL)
_CODEX_BADGE_RE = re.compile(r"!\[(P[0-3])\s+Badge\]", re.IGNORECASE)
_CODEX_TITLE_RE = re.compile(r"!\[P[0-3]\s+Badge\]\([^)]*\)\s*(?:</sub>)*\s*(.+?)\*\*", re.DOTALL)
_SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


@dataclass(frozen=True)
class WatchSpec:
    """Immutable binding between a pushed PR commit and the agent session that owns it."""

    repo: str
    pr_number: int
    commit_sha: str
    run_id: int
    session_id: str
    workdir: str
    provider: str = "claude"
    model: str = ""
    fast_fail: bool = False
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS
    permission_mode: str = ""
    allowed_tools: tuple[str, ...] = ()
    check_local_head: bool = True
    respect_codex_review: bool = True
    codex_min_severity: str = DEFAULT_CODEX_MIN_SEVERITY
    codex_wait_seconds: int = DEFAULT_CODEX_WAIT_SECONDS
    state_dir: str = ""

    def resolved_state_dir(self) -> pathlib.Path:
        if self.state_dir:
            return pathlib.Path(self.state_dir)
        return pathlib.Path(self.workdir) / DEFAULT_STATE_DIR


@dataclass(frozen=True)
class JobStatus:
    name: str
    status: str
    conclusion: str
    database_id: int | None = None
    url: str = ""

    @property
    def failed(self) -> bool:
        return self.status == "completed" and self.conclusion in {"failure", "timed_out", "startup_failure"}


@dataclass(frozen=True)
class RunSnapshot:
    run_id: int
    status: str
    conclusion: str
    head_sha: str
    url: str
    jobs: tuple[JobStatus, ...] = ()

    @property
    def is_completed(self) -> bool:
        return self.status == "completed"

    @property
    def is_cancelled(self) -> bool:
        return self.conclusion in {"cancelled", "skipped", "stale"}

    @property
    def is_success(self) -> bool:
        return self.is_completed and self.conclusion == "success"

    @property
    def failed_jobs(self) -> tuple[JobStatus, ...]:
        return tuple(j for j in self.jobs if j.failed)


@dataclass(frozen=True)
class CodexFinding:
    comment_id: int
    severity: str  # "P0" | "P1" | "P2" | "P3"
    path: str
    line: int | None
    title: str
    body: str
    commit_id: str = ""
    url: str = ""

    def meets_threshold(self, min_severity: str) -> bool:
        rank = _SEVERITY_RANK.get(self.severity.upper(), 99)
        threshold = _SEVERITY_RANK.get(min_severity.upper(), 2)
        return rank <= threshold


@dataclass(frozen=True)
class CodexReviewState:
    commit_sha: str
    status: str  # "completed" | "in_progress" | "pending" | "none"
    has_any_findings: bool = False
    has_unresolved_findings: bool = False
    security_status: str | None = None
    security_has_unresolved: bool = False
    findings: tuple[CodexFinding, ...] = ()

    @property
    def is_completed(self) -> bool:
        if self.status != "completed":
            return False
        if self.security_status not in (None, "", "completed"):
            return False
        return True

    def blocking_findings(self, min_severity: str = DEFAULT_CODEX_MIN_SEVERITY) -> tuple[CodexFinding, ...]:
        if self.is_completed and not self.has_unresolved_findings and not self.security_has_unresolved:
            return ()
        return tuple(f for f in self.findings if f.meets_threshold(min_severity))


def parse_codex_state_from_comments(
    issue_comments: list[dict[str, Any]],
    review_comments: list[dict[str, Any]],
    commit_sha: str,
    *,
    resolved_comment_ids: set[int] | frozenset[int] = frozenset(),
) -> CodexReviewState:
    """Parse ``chatgpt-codex-connector[bot]`` state metadata and unresolved inline findings for ``commit_sha``."""
    state_payload: dict[str, Any] | None = None
    for comment in reversed(issue_comments):
        login = ((comment.get("user") or {}).get("login") or "").lower()
        if login not in CODEX_BOT_LOGINS:
            continue
        body = comment.get("body") or ""
        m = _CODEX_STATE_RE.search(body)
        if m:
            try:
                state_payload = json.loads(m.group(1))
                break
            except json.JSONDecodeError:
                continue

    findings: list[CodexFinding] = []
    for rc in review_comments:
        login = ((rc.get("user") or {}).get("login") or "").lower()
        if login not in CODEX_BOT_LOGINS:
            continue
        comment_id = int(rc.get("id") or 0)
        if comment_id and comment_id in resolved_comment_ids:
            continue
        body = rc.get("body") or ""
        if "codex-code-review-finding" not in body and "codex-security-review-finding" not in body:
            continue
        rc_sha = str(rc.get("original_commit_id") or rc.get("commit_id") or "")
        if commit_sha and rc_sha and not rc_sha.startswith(commit_sha) and not commit_sha.startswith(rc_sha):
            continue
        badge = _CODEX_BADGE_RE.search(body)
        severity = badge.group(1).upper() if badge else "P2"
        title_match = _CODEX_TITLE_RE.search(body)
        title = title_match.group(1).strip() if title_match else body.splitlines()[0].strip()[:120]
        findings.append(
            CodexFinding(
                comment_id=comment_id,
                severity=severity,
                path=str(rc.get("path") or ""),
                line=rc.get("line") or rc.get("original_line"),
                title=title,
                body=body.strip(),
                commit_id=rc_sha,
                url=str(rc.get("html_url") or ""),
            )
        )

    if state_payload is None:
        return CodexReviewState(commit_sha=commit_sha, status="none", findings=tuple(findings))

    code_rev = state_payload.get("code_review") or {}
    sec_rev = state_payload.get("security_review") or {}
    rev_sha = str(code_rev.get("commit_sha") or "")
    matches_sha = not commit_sha or not rev_sha or rev_sha.startswith(commit_sha) or commit_sha.startswith(rev_sha)
    if not matches_sha:
        # Summary comment still reflects an older commit; treat current SHA as pending.
        return CodexReviewState(commit_sha=commit_sha, status="pending", findings=tuple(findings))

    sec_sha = str(sec_rev.get("commit_sha") or "")
    sec_matches_sha = not commit_sha or not sec_sha or sec_sha.startswith(commit_sha) or commit_sha.startswith(sec_sha)
    sec_status = sec_rev.get("status") if sec_matches_sha else None
    sec_unresolved = bool(sec_rev.get("has_unresolved_findings")) if sec_matches_sha else False
    has_unresolved = bool(code_rev.get("has_unresolved_findings"))
    code_status = str(code_rev.get("status") or "pending")
    if code_status == "completed" and sec_status in (None, "", "completed") and not has_unresolved and not sec_unresolved:
        findings = []

    return CodexReviewState(
        commit_sha=rev_sha or commit_sha,
        status=code_status,
        has_any_findings=bool(code_rev.get("has_any_findings")),
        has_unresolved_findings=has_unresolved,
        security_status=sec_status,
        security_has_unresolved=sec_unresolved,
        findings=tuple(findings),
    )


@dataclass(frozen=True)
class FailureReport:
    repo: str
    pr_number: int
    run_id: int
    commit_sha: str
    run_url: str
    trigger_mode: str  # "full_gate" | "fast_fail" | "codex_review" | "webhook:..."
    failed_jobs: tuple[dict[str, Any], ...]
    gate_results: dict[str, Any]
    failed_log_tail: str
    codex_findings: tuple[CodexFinding, ...] = ()
    generated_at: str = field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())

    def to_markdown(self) -> str:
        lines = [
            f"# CI & Review Failure Report ({self.repo} PR #{self.pr_number})",
            "",
            f"- **Commit SHA**: `{self.commit_sha}`",
            f"- **Run ID**: `{self.run_id}` ({self.run_url})",
            f"- **Mode**: `{self.trigger_mode}`",
            f"- **Generated**: `{self.generated_at}`",
            "",
        ]
        if self.failed_jobs:
            lines.append("## Failed CI Jobs")
            for job in self.failed_jobs:
                url_part = f" — {job['url']}" if job.get("url") else ""
                lines.append(f"- **{job['name']}**: `{job['conclusion']}`{url_part}")
            lines.append("")
        if self.codex_findings:
            lines.append("## Unresolved Codex Review Findings")
            for f in self.codex_findings:
                loc = f"`{f.path}:{f.line}`" if f.line else f"`{f.path}`"
                lines.append(f"### [{f.severity}] {f.title} ({loc})")
                if f.url:
                    lines.append(f"- Comment: {f.url}")
                lines.append("")
                lines.append(f.body)
                lines.append("")
        if self.gate_results:
            lines.append("## Gate Summary (`gate-results.json`)")
            lines.append("```json")
            lines.append(json.dumps(self.gate_results, indent=2, sort_keys=True))
            lines.append("```")
            lines.append("")
        if self.failed_log_tail.strip():
            lines.append("## Failed Step Logs (bounded tail)")
            lines.append("```text")
            lines.append(self.failed_log_tail.strip())
            lines.append("```")
            lines.append("")
        return "\n".join(lines)


class AgentResumeAdapter(Protocol):
    """Strategy interface for resuming a stateful coding-agent CLI session."""

    name: str

    def build_command(self, spec: WatchSpec, prompt: str) -> list[str]: ...


class ClaudeCodeAdapter:
    """Resumes a Claude Code CLI session (Opus / Sonnet) in deterministic headless mode.

    Always uses explicit ``--resume <session_id>`` (never ``--continue``) so parallel PR worktrees
    cannot cross-contaminate sessions. Model defaults to ``$CLAUDE_MODEL`` or ``opus``, and accepts
    any explicit Claude model ID (e.g. ``opus``, ``claude-opus-4-6``, ``claude-opus-5-5``).
    """

    name = "claude"

    def build_command(self, spec: WatchSpec, prompt: str) -> list[str]:
        model = spec.model or os.getenv("CLAUDE_MODEL", "opus")
        cmd = [
            os.getenv("CLAUDE_BIN", "claude"),
            "--resume",
            spec.session_id,
            "--model",
            model,
        ]
        if spec.permission_mode:
            cmd.extend(["--permission-mode", spec.permission_mode])
        if spec.allowed_tools:
            cmd.extend(["--allowedTools", ",".join(spec.allowed_tools)])
        cmd.extend(["-p", prompt])
        return cmd


class GeminiCliAdapter:
    """Resumes a Gemini CLI session in deterministic non-interactive mode."""

    name = "gemini"

    def build_command(self, spec: WatchSpec, prompt: str) -> list[str]:
        model = spec.model or os.getenv("GEMINI_MODEL", "")
        cmd = [
            os.getenv("GEMINI_BIN", "gemini"),
            "--resume",
            spec.session_id,
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(["--prompt", prompt])
        return cmd


_ADAPTERS: dict[str, AgentResumeAdapter] = {
    "claude": ClaudeCodeAdapter(),
    "gemini": GeminiCliAdapter(),
}


def get_adapter(provider: str) -> AgentResumeAdapter:
    key = provider.strip().lower()
    if key not in _ADAPTERS:
        raise ValueError(f"Unsupported provider {provider!r}; expected one of: {', '.join(sorted(_ADAPTERS))}")
    return _ADAPTERS[key]


class GitHubClient(Protocol):
    """Port abstracting ``gh`` / ``git`` queries so watcher logic is 100% unit-testable."""

    def get_run(self, repo: str, run_id: int) -> RunSnapshot: ...

    def get_pr_head_sha(self, repo: str, pr_number: int) -> str: ...

    def get_local_head_sha(self, workdir: str) -> str: ...

    def fetch_gate_results(self, repo: str, run_id: int) -> dict[str, Any]: ...

    def fetch_failed_logs(self, repo: str, run_id: int, job_ids: tuple[int, ...] = ()) -> str: ...

    def get_codex_review_state(self, repo: str, pr_number: int, commit_sha: str) -> CodexReviewState: ...


def _truncate_log_tail(
    text: str, *, max_lines: int = DEFAULT_MAX_LOG_LINES, max_chars: int = DEFAULT_MAX_LOG_CHARS
) -> str:
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = [f"... ({len(lines) - max_lines} earlier lines omitted) ...", *lines[-max_lines:]]
    joined = "\n".join(lines)
    if len(joined) > max_chars:
        joined = "... (truncated) ...\n" + joined[-max_chars:]
    return joined


class CliGitHubClient:
    """Production adapter backed by ``gh`` and ``git`` CLIs."""

    def _run(self, cmd: list[str], *, cwd: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=check)

    def get_run(self, repo: str, run_id: int) -> RunSnapshot:
        proc = self._run(
            [
                "gh",
                "run",
                "view",
                str(run_id),
                "--repo",
                repo,
                "--json",
                "databaseId,status,conclusion,headSha,url,jobs",
            ]
        )
        raw = json.loads(proc.stdout)
        jobs = tuple(
            JobStatus(
                name=str(j.get("name") or ""),
                status=str(j.get("status") or ""),
                conclusion=str(j.get("conclusion") or ""),
                database_id=j.get("databaseId"),
                url=str(j.get("url") or ""),
            )
            for j in (raw.get("jobs") or [])
        )
        return RunSnapshot(
            run_id=int(raw.get("databaseId") or run_id),
            status=str(raw.get("status") or ""),
            conclusion=str(raw.get("conclusion") or ""),
            head_sha=str(raw.get("headSha") or ""),
            url=str(raw.get("url") or ""),
            jobs=jobs,
        )

    def get_pr_head_sha(self, repo: str, pr_number: int) -> str:
        proc = self._run(
            ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid", "-q", ".headRefOid"]
        )
        return proc.stdout.strip()

    def get_local_head_sha(self, workdir: str) -> str:
        proc = self._run(["git", "-C", workdir, "rev-parse", "HEAD"])
        return proc.stdout.strip()

    def fetch_gate_results(self, repo: str, run_id: int) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="xgpu-gate-") as tmp:
            merged_try = self._run(
                ["gh", "run", "download", str(run_id), "--repo", repo, "-n", MERGED_GATE_ARTIFACT, "-D", tmp],
                check=False,
            )
            if merged_try.returncode != 0:
                self._run(
                    ["gh", "run", "download", str(run_id), "--repo", repo, "-p", "gate-*", "-D", tmp],
                    check=False,
                )
            combined: dict[str, Any] = {}
            for path in sorted(pathlib.Path(tmp).rglob("gate-results.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        combined.update(data)
                except Exception:
                    continue
            return combined

    def fetch_failed_logs(self, repo: str, run_id: int, job_ids: tuple[int, ...] = ()) -> str:
        chunks: list[str] = []
        if job_ids:
            for jid in job_ids:
                proc = self._run(
                    ["gh", "run", "view", str(run_id), "--repo", repo, "--job", str(jid), "--log-failed"],
                    check=False,
                )
                if proc.stdout.strip():
                    chunks.append(proc.stdout)
        if not chunks:
            proc = self._run(["gh", "run", "view", str(run_id), "--repo", repo, "--log-failed"], check=False)
            if proc.stdout.strip():
                chunks.append(proc.stdout)
        return _truncate_log_tail("\n".join(chunks))

    def _fetch_resolved_comment_ids(self, repo: str, pr_number: int) -> set[int]:
        if "/" not in repo:
            return set()
        owner, name = repo.split("/", 1)
        query = (
            "query($owner:String!,$name:String!,$pr:Int!,$after:String){"
            "repository(owner:$owner,name:$name){pullRequest(number:$pr){"
            "reviewThreads(first:100,after:$after){"
            "pageInfo{hasNextPage endCursor}"
            "nodes{isResolved comments(first:50){nodes{databaseId}}}"
            "}}}}"
        )
        resolved: set[int] = set()
        cursor: str | None = None
        while True:
            cmd = [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"pr={pr_number}",
            ]
            if cursor is not None:
                cmd.extend(["-f", f"after={cursor}"])
            proc = self._run(cmd, check=False)
            if proc.returncode != 0 or not proc.stdout.strip():
                return resolved
            try:
                payload = json.loads(proc.stdout)
                review_threads = (
                    (((payload.get("data") or {}).get("repository") or {}).get("pullRequest") or {})
                    .get("reviewThreads")
                    or {}
                )
            except Exception:
                return resolved
            for thread in review_threads.get("nodes") or []:
                if not thread or not thread.get("isResolved"):
                    continue
                for c in ((thread.get("comments") or {}).get("nodes") or []):
                    if c and c.get("databaseId") is not None:
                        resolved.add(int(c["databaseId"]))
            page_info = review_threads.get("pageInfo") or {}
            next_cursor = page_info.get("endCursor")
            if not page_info.get("hasNextPage") or not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        return resolved

    def get_codex_review_state(self, repo: str, pr_number: int, commit_sha: str) -> CodexReviewState:
        issue_proc = self._run(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr_number}/comments"], check=False
        )
        review_proc = self._run(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/pulls/{pr_number}/comments"], check=False
        )
        # Fail closed: never treat transient GitHub API errors as a clean review with zero findings.
        if issue_proc.returncode != 0 or review_proc.returncode != 0:
            return CodexReviewState(commit_sha=commit_sha, status="error")
        try:
            issue_comments = _parse_paginated_json_array(issue_proc.stdout) if issue_proc.stdout.strip() else []
            review_comments = _parse_paginated_json_array(review_proc.stdout) if review_proc.stdout.strip() else []
        except json.JSONDecodeError:
            return CodexReviewState(commit_sha=commit_sha, status="error")
        resolved_ids = self._fetch_resolved_comment_ids(repo, pr_number) if review_comments else set()
        return parse_codex_state_from_comments(
            issue_comments,
            review_comments,
            commit_sha,
            resolved_comment_ids=resolved_ids,
        )


def _parse_paginated_json_array(raw: str) -> list[dict[str, Any]]:
    """Decode single, slurped, or concatenated multi-page JSON arrays emitted by ``gh api --paginate``."""
    decoder = json.JSONDecoder()
    items: list[dict[str, Any]] = []
    idx = 0
    length = len(raw)
    while idx < length:
        while idx < length and raw[idx].isspace():
            idx += 1
        if idx >= length:
            break
        chunk, idx = decoder.raw_decode(raw, idx)
        if isinstance(chunk, list):
            for el in chunk:
                if isinstance(el, list):
                    items.extend(x for x in el if isinstance(x, dict))
                elif isinstance(el, dict):
                    items.append(el)
        elif isinstance(chunk, dict):
            items.append(chunk)
    return items


class WatcherStateStore:
    """Durable JSON state plus atomic claim locks preventing duplicate/concurrent resumes."""

    def __init__(self, state_dir: pathlib.Path) -> None:
        self.state_dir = state_dir
        self.state_file = state_dir / "state.json"
        self.claims_dir = state_dir / "claims"

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"sessions": {}}
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {"sessions": {}}

    def _save(self, payload: dict[str, Any]) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_file)

    def _key(self, spec: WatchSpec) -> str:
        return f"{spec.repo}#pr-{spec.pr_number}:{spec.session_id}"

    def _claim_path(self, claim_key: str) -> pathlib.Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", claim_key)
        return self.claims_dir / f"{safe}.claim"

    def try_claim(self, claim_key: str) -> bool:
        """Atomically claim a callback key via O_CREAT|O_EXCL so duplicates never double-resume."""
        self.claims_dir.mkdir(parents=True, exist_ok=True)
        claim_path = self._claim_path(claim_key)
        try:
            fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        try:
            payload = json.dumps({"pid": os.getpid(), "claimed_at": datetime.datetime.now(datetime.timezone.utc).isoformat()})
            os.write(fd, payload.encode("utf-8"))
        finally:
            os.close(fd)
        return True

    def release_claim(self, claim_key: str) -> None:
        """Release a callback claim when resume execution fails so retries within budget can proceed."""
        with contextlib.suppress(FileNotFoundError):
            self._claim_path(claim_key).unlink()

    @contextlib.contextmanager
    def worktree_lock(self) -> Iterator[bool]:
        """Acquire an OS-managed non-blocking exclusive worktree lock (auto-released by kernel on crash/SIGTERM)."""
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_dir / "active-resume.lock"
        fh = open(lock_path, "a+b")
        acquired = False
        try:
            if os.name == "nt":
                import msvcrt

                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError:
                    acquired = False
            else:
                import fcntl

                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    acquired = False
            if not acquired:
                yield False
                return
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n".encode("utf-8"))
            fh.flush()
            yield True
        finally:
            if acquired:
                if os.name == "nt":
                    import msvcrt

                    with contextlib.suppress(OSError):
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    with contextlib.suppress(OSError):
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()

    def record_watch_started(self, spec: WatchSpec) -> None:
        data = self._load()
        entry = data["sessions"].setdefault(self._key(spec), {"attempts": 0, "history": []})
        entry["spec"] = asdict(spec)
        entry["last_status"] = "watching"
        entry["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self._save(data)

    def attempts_used(self, spec: WatchSpec) -> int:
        data = self._load()
        return int(data["sessions"].get(self._key(spec), {}).get("attempts", 0))

    def record_outcome(
        self,
        spec: WatchSpec,
        *,
        status: str,
        detail: str,
        report_path: str | None = None,
        increment_attempt: bool = False,
    ) -> int:
        data = self._load()
        entry = data["sessions"].setdefault(self._key(spec), {"attempts": 0, "history": []})
        if increment_attempt:
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
        entry["last_status"] = status
        entry["last_detail"] = detail
        if report_path:
            entry["last_report_path"] = report_path
        entry["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        entry["history"].append(
            {
                "at": entry["updated_at"],
                "run_id": spec.run_id,
                "commit_sha": spec.commit_sha,
                "status": status,
                "detail": detail,
                "report_path": report_path,
            }
        )
        self._save(data)
        return int(entry["attempts"])


@dataclass(frozen=True)
class WatchDecision:
    action: str  # "success" | "resumed" | "skipped_stale" | "skipped_cancelled" | "skipped_budget" | "skipped_other_run" | "skipped_duplicate" | "skipped_busy" | "dry_run"
    detail: str
    report_path: str | None = None
    command: tuple[str, ...] = ()


def build_resume_prompt(spec: WatchSpec, report_path: pathlib.Path, report: FailureReport) -> str:
    reasons: list[str] = []
    if report.failed_jobs:
        reasons.append("CI failures: " + ", ".join(j["name"] for j in report.failed_jobs))
    if report.codex_findings:
        reasons.append(f"{len(report.codex_findings)} unresolved Codex Review finding(s)")
    summary = "; ".join(reasons) or "pre-merge failure"
    return (
        f"PR #{spec.pr_number} ({spec.repo}, commit {spec.commit_sha[:12]}, run {report.run_id}) requires attention "
        f"({summary}). "
        f"Read the structured report at {report_path}, verify git HEAD matches {spec.commit_sha[:12]}, "
        f"fix every root cause cleanly (DRY, with tests), push the fix, re-attach the detached watcher on the new HEAD SHA "
        f"(do NOT comment '@codex review' — Codex runs once per PR), and end your turn."
    )


def _check_freshness_guards(spec: WatchSpec, snapshot: RunSnapshot, gh: GitHubClient, store: WatcherStateStore) -> WatchDecision | None:
    if spec.run_id > 0 and snapshot.run_id != spec.run_id:
        detail = f"event run {snapshot.run_id} != configured run {spec.run_id}"
        store.record_outcome(spec, status="skipped_other_run", detail=detail)
        return WatchDecision(action="skipped_other_run", detail=detail)

    if snapshot.head_sha and snapshot.head_sha != spec.commit_sha:
        detail = f"run SHA {snapshot.head_sha[:12]} != expected {spec.commit_sha[:12]}"
        store.record_outcome(spec, status="skipped_stale", detail=detail)
        return WatchDecision(action="skipped_stale", detail=detail)

    current_pr_sha = gh.get_pr_head_sha(spec.repo, spec.pr_number)
    if current_pr_sha and current_pr_sha != spec.commit_sha:
        detail = f"PR #{spec.pr_number} moved to {current_pr_sha[:12]} (expected {spec.commit_sha[:12]})"
        store.record_outcome(spec, status="skipped_stale", detail=detail)
        return WatchDecision(action="skipped_stale", detail=detail)

    if spec.check_local_head:
        local_head = gh.get_local_head_sha(spec.workdir)
        if local_head and local_head != spec.commit_sha:
            detail = f"local HEAD {local_head[:12]} != expected {spec.commit_sha[:12]} in {spec.workdir}"
            store.record_outcome(spec, status="skipped_stale", detail=detail)
            return WatchDecision(action="skipped_stale", detail=detail)

    return None


def _execute_resume(
    spec: WatchSpec,
    snapshot: RunSnapshot,
    report: FailureReport,
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    claim_key: str,
    dry_run: bool = False,
    exec_fn=None,
) -> WatchDecision:
    guard = _check_freshness_guards(spec, snapshot, gh, store)
    if guard is not None:
        return guard

    reports_dir = spec.resolved_state_dir() / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / f"pr-{spec.pr_number}-run-{report.run_id}-{spec.commit_sha[:12]}.md"
    report_path.write_text(report.to_markdown(), encoding="utf-8")

    adapter = get_adapter(spec.provider)
    prompt = build_resume_prompt(spec, report_path, report)
    cmd = adapter.build_command(spec, prompt)

    if dry_run:
        used = store.attempts_used(spec)
        if used >= spec.max_attempts:
            detail = f"retry budget exhausted ({used}/{spec.max_attempts}) for PR #{spec.pr_number}"
            store.record_outcome(spec, status="skipped_budget", detail=detail)
            return WatchDecision(action="skipped_budget", detail=detail)
        store.record_outcome(
            spec, status="dry_run", detail=f"would run: {shlex.join(cmd)}", report_path=str(report_path)
        )
        return WatchDecision(
            action="dry_run",
            detail=f"Dry-run prepared report at {report_path}",
            report_path=str(report_path),
            command=tuple(cmd),
        )

    # Acquire worktree lock BEFORE creating a permanent callback claim so lock contention
    # returns skipped_busy without poisoning future deliveries as skipped_duplicate.
    with store.worktree_lock() as locked:
        if not locked:
            detail = f"another agent resume is already running in {spec.workdir}"
            store.record_outcome(spec, status="skipped_busy", detail=detail, report_path=str(report_path))
            return WatchDecision(action="skipped_busy", detail=detail, report_path=str(report_path))
        locked_guard = _check_freshness_guards(spec, snapshot, gh, store)
        if locked_guard is not None:
            return locked_guard
        used = store.attempts_used(spec)
        if used >= spec.max_attempts:
            detail = f"retry budget exhausted ({used}/{spec.max_attempts}) for PR #{spec.pr_number}"
            store.record_outcome(spec, status="skipped_budget", detail=detail)
            return WatchDecision(action="skipped_budget", detail=detail)
        if not store.try_claim(claim_key):
            detail = f"callback already claimed ({claim_key})"
            store.record_outcome(spec, status="skipped_duplicate", detail=detail)
            return WatchDecision(action="skipped_duplicate", detail=detail)
        attempt_no = store.record_outcome(
            spec,
            status="resuming",
            detail=f"attempt {used + 1}/{spec.max_attempts} via {adapter.name}",
            report_path=str(report_path),
            increment_attempt=True,
        )
        runner = exec_fn or subprocess.run
        try:
            proc = runner(cmd, cwd=spec.workdir, check=False)
            rc = int(getattr(proc, "returncode", 0))
        except Exception as exc:
            store.release_claim(claim_key)
            detail = f"{adapter.name} attempt {attempt_no} launch error: {exc}"
            store.record_outcome(spec, status="resume_error", detail=detail, report_path=str(report_path))
            return WatchDecision(
                action="resume_error",
                detail=detail,
                report_path=str(report_path),
                command=tuple(cmd),
            )
        if rc != 0:
            store.release_claim(claim_key)
            detail = f"{adapter.name} attempt {attempt_no} exited with code {rc}"
            store.record_outcome(spec, status="resume_error", detail=detail, report_path=str(report_path))
            return WatchDecision(
                action="resume_error",
                detail=detail,
                report_path=str(report_path),
                command=tuple(cmd),
            )
        store.record_outcome(
            spec,
            status="resumed",
            detail=f"{adapter.name} attempt {attempt_no} exited with code 0",
            report_path=str(report_path),
        )
        return WatchDecision(
            action="resumed",
            detail=f"Resumed {adapter.name} session {spec.session_id} (attempt {attempt_no}, exit 0)",
            report_path=str(report_path),
            command=tuple(cmd),
        )


def wait_for_codex_review(
    spec: WatchSpec,
    gh: GitHubClient,
    *,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> CodexReviewState:
    """Poll Codex review summary comment until completed for ``spec.commit_sha`` or timeout."""
    deadline = clock_fn() + max(0, spec.codex_wait_seconds)
    while True:
        state = gh.get_codex_review_state(spec.repo, spec.pr_number, spec.commit_sha)
        if state.is_completed or clock_fn() >= deadline:
            return state
        sleep_fn(spec.poll_interval_seconds)


def evaluate_and_act(
    spec: WatchSpec,
    snapshot: RunSnapshot,
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    trigger_mode: str,
    dry_run: bool = False,
    exec_fn=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> WatchDecision:
    """Apply run-binding, staleness, Codex-review, deduplication, and budget guardrails."""
    if spec.run_id > 0 and snapshot.run_id != spec.run_id:
        detail = f"event run {snapshot.run_id} != configured run {spec.run_id}"
        store.record_outcome(spec, status="skipped_other_run", detail=detail)
        return WatchDecision(action="skipped_other_run", detail=detail)

    if snapshot.is_cancelled:
        store.record_outcome(spec, status="cancelled", detail=f"run {snapshot.run_id} {snapshot.conclusion}")
        return WatchDecision(action="skipped_cancelled", detail=f"Run {snapshot.run_id} ended with {snapshot.conclusion}")

    guard = _check_freshness_guards(spec, snapshot, gh, store)
    if guard is not None:
        return guard

    if snapshot.is_success:
        if spec.respect_codex_review:
            codex_state = wait_for_codex_review(spec, gh, sleep_fn=sleep_fn, clock_fn=clock_fn)
            # Re-verify freshness after waiting for Codex Review so superseded commits never trigger edits.
            post_wait_guard = _check_freshness_guards(spec, snapshot, gh, store)
            if post_wait_guard is not None:
                return post_wait_guard
            blocking = codex_state.blocking_findings(spec.codex_min_severity)
            if blocking:
                report = FailureReport(
                    repo=spec.repo,
                    pr_number=spec.pr_number,
                    run_id=snapshot.run_id,
                    commit_sha=spec.commit_sha,
                    run_url=snapshot.url,
                    trigger_mode="codex_review",
                    failed_jobs=(),
                    gate_results={},
                    failed_log_tail="",
                    codex_findings=blocking,
                )
                return _execute_resume(
                    spec,
                    snapshot,
                    report,
                    gh,
                    store,
                    claim_key=f"pr-{spec.pr_number}-codex-{spec.commit_sha[:12]}",
                    dry_run=dry_run,
                    exec_fn=exec_fn,
                )
            if not codex_state.is_completed:
                detail = f"CI run {snapshot.run_id} succeeded, but Codex Review is still {codex_state.status} for {spec.commit_sha[:12]}"
                store.record_outcome(spec, status="codex_pending", detail=detail)
                return WatchDecision(action="codex_pending", detail=detail)
        store.record_outcome(spec, status="success", detail=f"run {snapshot.run_id} passed on {spec.commit_sha}")
        return WatchDecision(action="success", detail=f"Run {snapshot.run_id} succeeded (Codex clean); agent stays idle")

    failed_job_ids = tuple(j.database_id for j in snapshot.failed_jobs if j.database_id is not None)
    gate_results = gh.fetch_gate_results(spec.repo, snapshot.run_id)
    log_tail = gh.fetch_failed_logs(spec.repo, snapshot.run_id, job_ids=failed_job_ids)
    codex_findings: tuple[CodexFinding, ...] = ()
    if spec.respect_codex_review:
        codex_state = gh.get_codex_review_state(spec.repo, spec.pr_number, spec.commit_sha)
        codex_findings = codex_state.blocking_findings(spec.codex_min_severity)

    report = FailureReport(
        repo=spec.repo,
        pr_number=spec.pr_number,
        run_id=snapshot.run_id,
        commit_sha=spec.commit_sha,
        run_url=snapshot.url,
        trigger_mode=trigger_mode,
        failed_jobs=tuple(
            {"name": j.name, "conclusion": j.conclusion, "url": j.url, "id": j.database_id}
            for j in snapshot.failed_jobs
        ),
        gate_results=gate_results,
        failed_log_tail=log_tail,
        codex_findings=codex_findings,
    )
    return _execute_resume(
        spec,
        snapshot,
        report,
        gh,
        store,
        claim_key=f"pr-{spec.pr_number}-run-{snapshot.run_id}-{spec.commit_sha[:12]}",
        dry_run=dry_run,
        exec_fn=exec_fn,
    )


def watch_run(
    spec: WatchSpec,
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    dry_run: bool = False,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
    exec_fn=None,
) -> WatchDecision:
    """Poll a GitHub Actions run outside the agent session until completion or first fast-fail job."""
    store.record_watch_started(spec)
    while True:
        snap = gh.get_run(spec.repo, spec.run_id)
        if snap.is_completed:
            return evaluate_and_act(
                spec,
                snap,
                gh,
                store,
                trigger_mode="full_gate",
                dry_run=dry_run,
                exec_fn=exec_fn,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
            )
        if spec.fast_fail and snap.failed_jobs:
            return evaluate_and_act(
                spec,
                snap,
                gh,
                store,
                trigger_mode="fast_fail",
                dry_run=dry_run,
                exec_fn=exec_fn,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
            )
        sleep_fn(spec.poll_interval_seconds)


def parse_webhook_event(payload: dict[str, Any]) -> tuple[str, RunSnapshot] | None:
    """Parse a GitHub ``workflow_run`` or ``workflow_job`` (action=completed) webhook payload."""
    if payload.get("action") != "completed":
        return None
    if "workflow_run" in payload:
        wr = payload["workflow_run"]
        return (
            "workflow_run",
            RunSnapshot(
                run_id=int(wr["id"]),
                status=str(wr.get("status") or "completed"),
                conclusion=str(wr.get("conclusion") or ""),
                head_sha=str(wr.get("head_sha") or ""),
                url=str(wr.get("html_url") or ""),
            ),
        )
    if "workflow_job" in payload:
        wj = payload["workflow_job"]
        job = JobStatus(
            name=str(wj.get("name") or ""),
            status=str(wj.get("status") or "completed"),
            conclusion=str(wj.get("conclusion") or ""),
            database_id=int(wj["id"]) if wj.get("id") is not None else None,
            url=str(wj.get("html_url") or ""),
        )
        return (
            "workflow_job",
            RunSnapshot(
                run_id=int(wj["run_id"]),
                status="in_progress",
                conclusion=job.conclusion,
                head_sha=str(wj.get("head_sha") or ""),
                url=str(wj.get("run_url") or wj.get("html_url") or ""),
                jobs=(job,),
            ),
        )
    return None


def dispatch_webhook_event(
    spec: WatchSpec,
    payload: dict[str, Any],
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    dry_run: bool = False,
    exec_fn=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> WatchDecision:
    """Dispatch a GitHub webhook event honoring ``fast_fail``, ``run_id`` binding, and deduplication."""
    parsed = parse_webhook_event(payload)
    if parsed is None:
        return WatchDecision(action="ignored", detail="non-completed or unrecognized event")
    event_kind, snap = parsed

    if spec.run_id > 0 and snap.run_id != spec.run_id:
        detail = f"event run {snap.run_id} != configured run {spec.run_id}"
        store.record_outcome(spec, status="skipped_other_run", detail=detail)
        return WatchDecision(action="skipped_other_run", detail=detail)

    if event_kind == "workflow_job":
        if not spec.fast_fail:
            return WatchDecision(
                action="ignored",
                detail="workflow_job ignored in full-gate mode (pass --fast-fail to resume on first failed job)",
            )
        if not snap.failed_jobs:
            return WatchDecision(action="ignored", detail="workflow_job did not fail")
    elif event_kind == "workflow_run":
        snap = gh.get_run(spec.repo, snap.run_id)

    return evaluate_and_act(
        spec,
        snap,
        gh,
        store,
        trigger_mode=f"webhook:{event_kind}",
        dry_run=dry_run,
        exec_fn=exec_fn,
        sleep_fn=sleep_fn,
        clock_fn=clock_fn,
    )


def rewrite_detached_argv(raw_argv: list[str], spec: WatchSpec) -> list[str]:
    """Strip ``--detach``, normalize ``--workdir`` to ``spec.workdir``, and pin ``--run-id``."""
    out: list[str] = []
    i = 0
    saw_workdir = False
    saw_run_id = False
    while i < len(raw_argv):
        arg = raw_argv[i]
        if arg == "--detach":
            i += 1
            continue
        if arg == "--workdir":
            out.extend(["--workdir", spec.workdir])
            saw_workdir = True
            i += 2
            continue
        if arg.startswith("--workdir="):
            out.extend(["--workdir", spec.workdir])
            saw_workdir = True
            i += 1
            continue
        if arg == "--run-id":
            out.extend(["--run-id", str(spec.run_id)])
            saw_run_id = True
            i += 2
            continue
        if arg.startswith("--run-id="):
            out.extend(["--run-id", str(spec.run_id)])
            saw_run_id = True
            i += 1
            continue
        out.append(arg)
        i += 1
    if not saw_workdir:
        out.extend(["--workdir", spec.workdir])
    if not saw_run_id and spec.run_id > 0:
        out.extend(["--run-id", str(spec.run_id)])
    return out


def _autodetect_run_id(repo: str, commit_sha: str, workflow: str = "pre-merge.yml") -> int:
    for _ in range(12):
        proc = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                workflow,
                "--commit",
                commit_sha,
                "--limit",
                "1",
                "--json",
                "databaseId",
                "-q",
                ".[0].databaseId",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
        time.sleep(2)
    raise RuntimeError(f"Could not find workflow run ({workflow}) for {repo}@{commit_sha}")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Async CI & Codex Review callback/watcher for Claude Code (Opus) and Gemini CLI."
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo", required=True, help="GitHub repo in owner/name format")
        sp.add_argument("--pr", type=int, required=True, help="Pull request number")
        sp.add_argument("--sha", required=True, help="Expected commit SHA")
        sp.add_argument("--run-id", type=int, default=0, help="GitHub Actions run ID (auto-detected for watch if 0)")
        sp.add_argument("--workflow", default="pre-merge.yml", help="Workflow filename for run auto-detection")
        sp.add_argument("--session-id", required=True, help="Explicit Claude/Gemini session ID for --resume")
        sp.add_argument("--workdir", default=".", help="Local git repository/worktree directory")
        sp.add_argument("--provider", choices=sorted(_ADAPTERS), default="claude", help="Agent CLI provider")
        sp.add_argument("--model", default="", help="Model ID/alias (e.g. opus, claude-opus-5-5, gemini-2.5-pro)")
        sp.add_argument("--permission-mode", default="", help="Optional Claude Code --permission-mode (e.g. acceptEdits)")
        sp.add_argument("--allowed-tools", default="", help="Optional comma-separated Claude Code --allowedTools list")
        sp.add_argument("--fast-fail", action="store_true", help="Resume on first failed job instead of waiting for full gate")
        sp.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS, help="Max automated resume attempts")
        sp.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS, help="Polling interval in seconds")
        sp.add_argument("--no-local-head-check", action="store_true", help="Skip local git HEAD == expected SHA check")
        sp.add_argument("--no-codex-review", action="store_true", help="Do not wait for or enforce Codex Review findings")
        sp.add_argument(
            "--codex-min-severity",
            choices=["P0", "P1", "P2", "P3"],
            default=DEFAULT_CODEX_MIN_SEVERITY,
            help="Minimum Codex Review severity that triggers agent resume (default: P2)",
        )
        sp.add_argument(
            "--codex-wait-seconds",
            type=int,
            default=DEFAULT_CODEX_WAIT_SECONDS,
            help="Max seconds to wait for Codex Review completion after CI succeeds",
        )
        sp.add_argument("--state-dir", default="", help="Override watcher state/reports directory")
        sp.add_argument("--dry-run", action="store_true", help="Write report and print command without resuming")

    w = sub.add_parser("watch", help="Watch CI + Codex Review and resume the agent ONLY on failure/findings")
    _add_common(w)
    w.add_argument("--detach", action="store_true", help="Spawn a detached background watcher process and exit immediately")

    h = sub.add_parser("handle-event", help="Process a GitHub workflow_run / workflow_job webhook payload")
    _add_common(h)
    h.add_argument("--event-file", default="-", help="Path to webhook JSON payload (or '-' for stdin)")

    c = sub.add_parser("check-codex", help="Check Codex Review status for a PR commit (0=clean, 1=findings, 2=pending)")
    c.add_argument("--repo", required=True, help="GitHub repo in owner/name format")
    c.add_argument("--pr", type=int, required=True, help="Pull request number")
    c.add_argument("--sha", required=True, help="Commit SHA to verify")
    c.add_argument("--min-severity", choices=["P0", "P1", "P2", "P3"], default=DEFAULT_CODEX_MIN_SEVERITY)
    c.add_argument("--wait-seconds", type=int, default=0, help="Optional max seconds to wait for completion")
    c.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS)
    return p


def _spec_from_args(args: argparse.Namespace, *, autodetect_run_id: bool = True) -> WatchSpec:
    run_id = args.run_id
    if args.cmd == "watch" and run_id == 0 and autodetect_run_id:
        run_id = _autodetect_run_id(args.repo, args.sha, workflow=args.workflow)
    tools = tuple(t.strip() for t in args.allowed_tools.split(",") if t.strip())
    return WatchSpec(
        repo=args.repo,
        pr_number=args.pr,
        commit_sha=args.sha,
        run_id=run_id,
        session_id=args.session_id,
        workdir=str(pathlib.Path(args.workdir).resolve()),
        provider=args.provider,
        model=args.model,
        fast_fail=bool(args.fast_fail),
        max_attempts=args.max_attempts,
        poll_interval_seconds=args.interval,
        permission_mode=args.permission_mode,
        allowed_tools=tools,
        check_local_head=not args.no_local_head_check,
        respect_codex_review=not args.no_codex_review,
        codex_min_severity=args.codex_min_severity,
        codex_wait_seconds=args.codex_wait_seconds,
        state_dir=args.state_dir,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    raw_argv = argv if argv is not None else sys.argv[1:]
    args = parser.parse_args(raw_argv)
    gh = CliGitHubClient()

    if args.cmd == "check-codex":
        dummy_spec = WatchSpec(
            repo=args.repo,
            pr_number=args.pr,
            commit_sha=args.sha,
            run_id=0,
            session_id="check",
            workdir=".",
            poll_interval_seconds=args.interval,
            codex_min_severity=args.min_severity,
            codex_wait_seconds=args.wait_seconds,
        )
        state = wait_for_codex_review(dummy_spec, gh)
        blocking = state.blocking_findings(args.min_severity)
        print(
            json.dumps(
                {
                    "commit_sha": state.commit_sha,
                    "status": state.status,
                    "blocking_count": len(blocking),
                    "blocking_findings": [asdict(f) for f in blocking],
                },
                indent=2,
            )
        )
        if blocking:
            return 1
        if not state.is_completed:
            return 2
        return 0

    detaching = args.cmd == "watch" and bool(args.detach)
    spec = _spec_from_args(args, autodetect_run_id=not detaching)
    store = WatcherStateStore(spec.resolved_state_dir())

    if detaching:
        child_argv = rewrite_detached_argv(raw_argv, spec)
        log_dir = spec.resolved_state_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_suffix = f"run-{spec.run_id}" if spec.run_id > 0 else f"sha-{spec.commit_sha[:12]}"
        log_file = log_dir / f"pr-{spec.pr_number}-{log_suffix}.log"
        with open(log_file, "ab") as fh:
            proc = subprocess.Popen(
                [sys.executable, str(pathlib.Path(__file__).resolve()), *child_argv],
                cwd=spec.workdir,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=fh,
                start_new_session=True,
            )
        print(json.dumps({"detached": True, "pid": proc.pid, "run_id": spec.run_id, "log_file": str(log_file)}))
        return 0

    if args.cmd == "watch":
        decision = watch_run(spec, gh, store, dry_run=args.dry_run)
        print(json.dumps(asdict(decision), indent=2))
        return 2 if decision.action == "codex_pending" else 0

    raw_text = sys.stdin.read() if args.event_file == "-" else pathlib.Path(args.event_file).read_text(encoding="utf-8")
    decision = dispatch_webhook_event(spec, json.loads(raw_text), gh, store, dry_run=args.dry_run)
    print(json.dumps(asdict(decision), indent=2))
    return 2 if decision.action == "codex_pending" else 0


if __name__ == "__main__":
    raise SystemExit(main())
