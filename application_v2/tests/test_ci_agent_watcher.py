"""Unit tests for scripts/ci_agent_watcher.py (Claude Code Opus & Gemini CLI async CI callbacks)."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from dataclasses import dataclass

_SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "ci_agent_watcher.py"
_SPEC = importlib.util.spec_from_file_location("ci_agent_watcher", _SCRIPT_PATH)
assert _SPEC and _SPEC.loader
watcher = importlib.util.module_from_spec(_SPEC)
sys.modules["ci_agent_watcher"] = watcher
_SPEC.loader.exec_module(watcher)


@dataclass
class _FakeProc:
    returncode: int = 0


class _FakeGitHub:
    def __init__(
        self,
        snapshots: list,
        *,
        pr_head_sha: str,
        local_head_sha: str,
        gate_results: dict | None = None,
        failed_logs: str = "FAILED tests/test_x.py::test_a - AssertionError",
    ) -> None:
        self._snapshots = list(snapshots)
        self.pr_head_sha = pr_head_sha
        self.local_head_sha = local_head_sha
        self.gate_results = gate_results or {"unit-tests": {"passed": False, "detail": "1 failed"}}
        self.failed_logs = failed_logs

    def get_run(self, repo: str, run_id: int):
        if len(self._snapshots) > 1:
            return self._snapshots.pop(0)
        return self._snapshots[0]

    def get_pr_head_sha(self, repo: str, pr_number: int) -> str:
        return self.pr_head_sha

    def get_local_head_sha(self, workdir: str) -> str:
        return self.local_head_sha

    def fetch_gate_results(self, repo: str, run_id: int) -> dict:
        return dict(self.gate_results)

    def fetch_failed_logs(self, repo: str, run_id: int, job_ids=()) -> str:
        return self.failed_logs


def _base_spec(tmp_path: pathlib.Path, **overrides):
    defaults = dict(
        repo="TBS093A/xgpu-backend",
        pr_number=82,
        commit_sha="a" * 40,
        run_id=999111,
        session_id="sess-opus-42",
        workdir=str(tmp_path),
        provider="claude",
        model="claude-opus-5-5",
        permission_mode="acceptEdits",
        allowed_tools=("Bash", "Read", "Edit"),
        fast_fail=False,
        max_attempts=2,
        poll_interval_seconds=1,
    )
    defaults.update(overrides)
    return watcher.WatchSpec(**defaults)


def test_claude_opus_and_gemini_adapters_build_deterministic_resume_commands(tmp_path: pathlib.Path):
    spec_claude = _base_spec(tmp_path, provider="claude", model="claude-opus-5-5")
    cmd_claude = watcher.get_adapter("claude").build_command(spec_claude, "Fix lint error")
    assert cmd_claude[0] == "claude"
    assert "--resume" in cmd_claude and "sess-opus-42" in cmd_claude
    assert "--continue" not in cmd_claude
    assert "--model" in cmd_claude and "claude-opus-5-5" in cmd_claude
    assert "--permission-mode" in cmd_claude and "acceptEdits" in cmd_claude
    assert "--allowedTools" in cmd_claude and "Bash,Read,Edit" in cmd_claude
    assert cmd_claude[-2:] == ["-p", "Fix lint error"]

    spec_gemini = _base_spec(tmp_path, provider="gemini", model="gemini-2.5-pro")
    cmd_gemini = watcher.get_adapter("gemini").build_command(spec_gemini, "Fix pytest")
    assert cmd_gemini == [
        "gemini",
        "--resume",
        "sess-opus-42",
        "--model",
        "gemini-2.5-pro",
        "--prompt",
        "Fix pytest",
    ]


def test_success_records_state_and_never_wakes_agent(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    gh = _FakeGitHub(
        [
            watcher.RunSnapshot(
                run_id=999111,
                status="completed",
                conclusion="success",
                head_sha=spec.commit_sha,
                url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
            )
        ],
        pr_head_sha=spec.commit_sha,
        local_head_sha=spec.commit_sha,
    )
    invoked: list = []
    decision = watcher.watch_run(spec, gh, store, sleep_fn=lambda _: None, exec_fn=lambda *a, **kw: invoked.append(a))
    assert decision.action == "success"
    assert invoked == []
    assert store.attempts_used(spec) == 0


def test_fast_fail_resumes_claude_opus_before_full_gate_finishes_and_respects_budget(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, fast_fail=True, max_attempts=1)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    in_progress_with_failed_lint = watcher.RunSnapshot(
        run_id=999111,
        status="in_progress",
        conclusion="",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
        jobs=(
            watcher.JobStatus(name="lint", status="completed", conclusion="failure", database_id=101),
            watcher.JobStatus(name="tests (pytest)", status="in_progress", conclusion="", database_id=102),
        ),
    )
    gh = _FakeGitHub([in_progress_with_failed_lint], pr_head_sha=spec.commit_sha, local_head_sha=spec.commit_sha)
    executed: list[list[str]] = []

    def _fake_exec(cmd, cwd=None, check=False):
        executed.append(list(cmd))
        return _FakeProc(0)

    decision = watcher.watch_run(spec, gh, store, sleep_fn=lambda _: None, exec_fn=_fake_exec)
    assert decision.action == "resumed"
    assert len(executed) == 1
    assert "--model" in executed[0] and "claude-opus-5-5" in executed[0]
    assert decision.report_path is not None
    report_text = pathlib.Path(decision.report_path).read_text(encoding="utf-8")
    assert "## Failed Jobs" in report_text and "lint" in report_text
    assert "gate-results.json" in report_text

    # Second failure exceeds max_attempts=1 -> must stop instead of looping infinitely
    decision2 = watcher.evaluate_and_act(spec, in_progress_with_failed_lint, gh, store, trigger_mode="fast_fail")
    assert decision2.action == "skipped_budget"
    assert len(executed) == 1


def test_stale_pr_sha_or_dirty_local_head_skips_resume(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    failed_snap = watcher.RunSnapshot(
        run_id=999111,
        status="completed",
        conclusion="failure",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
    )

    # Case 1: PR has moved to a newer commit
    gh_stale_pr = _FakeGitHub([failed_snap], pr_head_sha="b" * 40, local_head_sha=spec.commit_sha)
    d1 = watcher.evaluate_and_act(spec, failed_snap, gh_stale_pr, store, trigger_mode="full_gate")
    assert d1.action == "skipped_stale"

    # Case 2: Local worktree checked out a different commit/branch
    gh_stale_local = _FakeGitHub([failed_snap], pr_head_sha=spec.commit_sha, local_head_sha="c" * 40)
    d2 = watcher.evaluate_and_act(spec, failed_snap, gh_stale_local, store, trigger_mode="full_gate")
    assert d2.action == "skipped_stale"


def test_parse_webhook_workflow_job_and_workflow_run_events():
    job_evt = {
        "action": "completed",
        "workflow_job": {
            "id": 555,
            "run_id": 888,
            "name": "tests (pytest)",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "a" * 40,
            "html_url": "https://github.com/TBS093A/xgpu-backend/actions/runs/888/job/555",
        },
    }
    kind, snap = watcher.parse_webhook_event(job_evt)
    assert kind == "workflow_job"
    assert snap.run_id == 888
    assert len(snap.failed_jobs) == 1
    assert snap.failed_jobs[0].name == "tests (pytest)"

    run_evt = {
        "action": "completed",
        "workflow_run": {
            "id": 888,
            "status": "completed",
            "conclusion": "success",
            "head_sha": "a" * 40,
            "html_url": "https://github.com/TBS093A/xgpu-backend/actions/runs/888",
        },
    }
    kind2, snap2 = watcher.parse_webhook_event(run_evt)
    assert kind2 == "workflow_run"
    assert snap2.is_success is True
