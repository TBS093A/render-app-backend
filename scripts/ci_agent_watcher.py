#!/usr/bin/env python3
"""Event-driven CI failure callback & watcher for coding agents (Claude Code CLI / Opus & Gemini CLI).

Design goals (Clean Architecture & DRY):
- End the agent turn immediately after ``git push``; resume the exact session ONLY when CI fails.
- Provider-agnostic ``AgentResumeAdapter`` supporting both Claude Code CLI (``claude --resume`` with
  configurable ``--model``, e.g. ``opus`` or ``claude-opus-5-5``) and Gemini CLI (``gemini --resume``).
- Stale-SHA and local-HEAD guardrails so superseded or cancelled runs never corrupt a newer branch.
- Supports both full-gate completion (default, batching all failures) and ``--fast-fail`` (wakes on
  the first failed job such as ``lint`` or ``tests (pytest)`` while slower jobs still run).
- Reuses XGPU's ``gate-results.json`` artifact plus a bounded ``gh run view --log-failed`` tail so
  resumed sessions get a compact, actionable failure report instead of raw megabytes of logs.
- Retry budget (``--max-attempts``) prevents infinite fix loops on flaky external infrastructure.
- Works zero-server via ``watch`` (or ``--detach``) AND via ``handle-event`` for GitHub
  ``workflow_run`` / ``workflow_job`` webhook callbacks.

Zero external dependencies (Python 3.11+ stdlib + ``gh`` / ``git`` CLIs).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

DEFAULT_STATE_DIR = ".xgpu-ci-watcher"
DEFAULT_MAX_LOG_LINES = 160
DEFAULT_MAX_LOG_CHARS = 12_000
DEFAULT_POLL_INTERVAL_SECONDS = 15
DEFAULT_MAX_ATTEMPTS = 3
MERGED_GATE_ARTIFACT = "pre-merge-gate-results"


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
class FailureReport:
    repo: str
    pr_number: int
    run_id: int
    commit_sha: str
    run_url: str
    trigger_mode: str  # "full_gate" | "fast_fail" | "webhook"
    failed_jobs: tuple[dict[str, Any], ...]
    gate_results: dict[str, Any]
    failed_log_tail: str
    generated_at: str = field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())

    def to_markdown(self) -> str:
        lines = [
            f"# CI Failure Report ({self.repo} PR #{self.pr_number})",
            "",
            f"- **Commit SHA**: `{self.commit_sha}`",
            f"- **Run ID**: `{self.run_id}` ({self.run_url})",
            f"- **Mode**: `{self.trigger_mode}`",
            f"- **Generated**: `{self.generated_at}`",
            "",
            "## Failed Jobs",
        ]
        if self.failed_jobs:
            for job in self.failed_jobs:
                url_part = f" — {job['url']}" if job.get("url") else ""
                lines.append(f"- **{job['name']}**: `{job['conclusion']}`{url_part}")
        else:
            lines.append("- (no individual failed job metadata reported)")
        lines.append("")
        if self.gate_results:
            lines.append("## Gate Summary (`gate-results.json`)")
            lines.append("```json")
            lines.append(json.dumps(self.gate_results, indent=2, sort_keys=True))
            lines.append("```")
            lines.append("")
        lines.append("## Failed Step Logs (bounded tail)")
        lines.append("```text")
        lines.append(self.failed_log_tail.strip() or "(no failed log output captured)")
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


def _truncate_log_tail(text: str, *, max_lines: int = DEFAULT_MAX_LOG_LINES, max_chars: int = DEFAULT_MAX_LOG_CHARS) -> str:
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
            # Prefer merged pre-merge-gate-results artifact; fall back to merging individual gate-* artifacts.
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


class WatcherStateStore:
    """Durable JSON state tracking watcher outcomes & retry counts per (repo, PR, session)."""

    def __init__(self, state_dir: pathlib.Path) -> None:
        self.state_dir = state_dir
        self.state_file = state_dir / "state.json"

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

    def record_outcome(self, spec: WatchSpec, *, status: str, detail: str, report_path: str | None = None, increment_attempt: bool = False) -> int:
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
    action: str  # "success" | "resumed" | "skipped_stale" | "skipped_cancelled" | "skipped_budget" | "dry_run"
    detail: str
    report_path: str | None = None
    command: tuple[str, ...] = ()


def build_resume_prompt(spec: WatchSpec, report_path: pathlib.Path, report: FailureReport) -> str:
    failed_names = ", ".join(j["name"] for j in report.failed_jobs) or "pre-merge"
    return (
        f"Pre-merge CI for {spec.repo} PR #{spec.pr_number} (commit {spec.commit_sha[:12]}, run {spec.run_id}) "
        f"failed on: {failed_names}. "
        f"Read the structured failure report at {report_path}, verify the current git working tree matches "
        f"{spec.commit_sha[:12]}, fix the root cause cleanly (DRY, with tests), push the fix, and end your turn."
    )


def evaluate_and_act(
    spec: WatchSpec,
    snapshot: RunSnapshot,
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    trigger_mode: str,
    dry_run: bool = False,
    exec_fn=None,
) -> WatchDecision:
    """Apply staleness/budget guardrails, build compact failure bundle, and resume the agent ONLY on failure."""
    if snapshot.is_cancelled:
        store.record_outcome(spec, status="cancelled", detail=f"run {snapshot.run_id} {snapshot.conclusion}")
        return WatchDecision(action="skipped_cancelled", detail=f"Run {snapshot.run_id} ended with {snapshot.conclusion}")

    if snapshot.is_success:
        store.record_outcome(spec, status="success", detail=f"run {snapshot.run_id} passed on {spec.commit_sha}")
        return WatchDecision(action="success", detail=f"Run {snapshot.run_id} succeeded; agent stays idle")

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

    used = store.attempts_used(spec)
    if used >= spec.max_attempts:
        detail = f"retry budget exhausted ({used}/{spec.max_attempts}) for PR #{spec.pr_number}"
        store.record_outcome(spec, status="skipped_budget", detail=detail)
        return WatchDecision(action="skipped_budget", detail=detail)

    failed_job_ids = tuple(j.database_id for j in snapshot.failed_jobs if j.database_id is not None)
    gate_results = gh.fetch_gate_results(spec.repo, snapshot.run_id)
    log_tail = gh.fetch_failed_logs(spec.repo, snapshot.run_id, job_ids=failed_job_ids)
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
    )

    reports_dir = spec.resolved_state_dir() / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / f"pr-{spec.pr_number}-run-{snapshot.run_id}-{spec.commit_sha[:12]}.md"
    report_path.write_text(report.to_markdown(), encoding="utf-8")

    adapter = get_adapter(spec.provider)
    prompt = build_resume_prompt(spec, report_path, report)
    cmd = adapter.build_command(spec, prompt)

    if dry_run:
        store.record_outcome(spec, status="dry_run", detail=f"would run: {shlex.join(cmd)}", report_path=str(report_path))
        return WatchDecision(
            action="dry_run",
            detail=f"Dry-run prepared failure report at {report_path}",
            report_path=str(report_path),
            command=tuple(cmd),
        )

    attempt_no = store.record_outcome(
        spec,
        status="resuming",
        detail=f"attempt {used + 1}/{spec.max_attempts} via {adapter.name}",
        report_path=str(report_path),
        increment_attempt=True,
    )
    runner = exec_fn or subprocess.run
    proc = runner(cmd, cwd=spec.workdir, check=False)
    rc = getattr(proc, "returncode", 0)
    store.record_outcome(
        spec,
        status="resumed" if rc == 0 else "resume_error",
        detail=f"{adapter.name} attempt {attempt_no} exited with code {rc}",
        report_path=str(report_path),
    )
    return WatchDecision(
        action="resumed",
        detail=f"Resumed {adapter.name} session {spec.session_id} (attempt {attempt_no}, exit {rc})",
        report_path=str(report_path),
        command=tuple(cmd),
    )


def watch_run(
    spec: WatchSpec,
    gh: GitHubClient,
    store: WatcherStateStore,
    *,
    dry_run: bool = False,
    sleep_fn=time.sleep,
    exec_fn=None,
) -> WatchDecision:
    """Poll a GitHub Actions run outside the agent session until completion or first fast-fail job."""
    store.record_watch_started(spec)
    while True:
        snap = gh.get_run(spec.repo, spec.run_id)
        if snap.is_completed:
            return evaluate_and_act(spec, snap, gh, store, trigger_mode="full_gate", dry_run=dry_run, exec_fn=exec_fn)
        if spec.fast_fail and snap.failed_jobs:
            return evaluate_and_act(spec, snap, gh, store, trigger_mode="fast_fail", dry_run=dry_run, exec_fn=exec_fn)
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
    p = argparse.ArgumentParser(description="Async CI watcher & callback resumer for Claude Code (Opus) and Gemini CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--repo", required=True, help="GitHub repo in owner/name format")
        sp.add_argument("--pr", type=int, required=True, help="Pull request number")
        sp.add_argument("--sha", required=True, help="Expected commit SHA")
        sp.add_argument("--run-id", type=int, default=0, help="GitHub Actions run ID (auto-detected if 0)")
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
        sp.add_argument("--state-dir", default="", help="Override watcher state/reports directory")
        sp.add_argument("--dry-run", action="store_true", help="Write failure report and print command without resuming")

    w = sub.add_parser("watch", help="Watch a CI run and resume the agent session ONLY on failure")
    _add_common(w)
    w.add_argument("--detach", action="store_true", help="Spawn a detached background watcher process and exit immediately")

    h = sub.add_parser("handle-event", help="Process a GitHub workflow_run / workflow_job webhook payload")
    _add_common(h)
    h.add_argument("--event-file", default="-", help="Path to webhook JSON payload (or '-' for stdin)")
    return p


def _spec_from_args(args: argparse.Namespace) -> WatchSpec:
    run_id = args.run_id or _autodetect_run_id(args.repo, args.sha, workflow=args.workflow)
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
        state_dir=args.state_dir,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    spec = _spec_from_args(args)
    store = WatcherStateStore(spec.resolved_state_dir())

    if args.cmd == "watch" and args.detach:
        child_argv = [a for a in (argv if argv is not None else sys.argv[1:]) if a != "--detach"]
        if "--run-id" not in child_argv:
            child_argv.extend(["--run-id", str(spec.run_id)])
        log_dir = spec.resolved_state_dir() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"pr-{spec.pr_number}-run-{spec.run_id}.log"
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

    gh = CliGitHubClient()
    if args.cmd == "watch":
        decision = watch_run(spec, gh, store, dry_run=args.dry_run)
        print(json.dumps(asdict(decision), indent=2))
        return 0

    raw_text = sys.stdin.read() if args.event_file == "-" else pathlib.Path(args.event_file).read_text(encoding="utf-8")
    parsed = parse_webhook_event(json.loads(raw_text))
    if parsed is None:
        print(json.dumps({"action": "ignored", "detail": "non-completed or unrecognized event"}))
        return 0
    event_kind, snap = parsed
    if event_kind == "workflow_job" and not snap.failed_jobs:
        print(json.dumps({"action": "ignored", "detail": "workflow_job did not fail"}))
        return 0
    if event_kind == "workflow_run":
        # Enrich with full job statuses from GitHub API
        snap = gh.get_run(spec.repo, snap.run_id)
    decision = evaluate_and_act(spec, snap, gh, store, trigger_mode=f"webhook:{event_kind}", dry_run=args.dry_run)
    print(json.dumps(asdict(decision), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
