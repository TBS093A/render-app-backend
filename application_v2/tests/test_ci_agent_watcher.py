"""Unit tests for scripts/ci_agent_watcher.py (Claude Code Opus, Gemini CLI & Codex Review enforcement)."""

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
        codex_state=None,
    ) -> None:
        self._snapshots = list(snapshots)
        self.pr_head_sha = pr_head_sha
        self.local_head_sha = local_head_sha
        self.gate_results = gate_results or {"unit-tests": {"passed": False, "detail": "1 failed"}}
        self.failed_logs = failed_logs
        self.codex_state = codex_state or watcher.CodexReviewState(commit_sha=pr_head_sha, status="completed")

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

    def get_codex_review_state(self, repo: str, pr_number: int, commit_sha: str):
        return self.codex_state


def _base_spec(tmp_path: pathlib.Path, **overrides):
    defaults = dict(
        repo="TBS093A/xgpu-backend",
        pr_number=83,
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
        respect_codex_review=True,
        codex_min_severity="P2",
        codex_wait_seconds=1,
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


def test_success_with_clean_codex_never_wakes_agent(tmp_path: pathlib.Path):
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
        codex_state=watcher.CodexReviewState(commit_sha=spec.commit_sha, status="completed"),
    )
    invoked: list = []
    decision = watcher.watch_run(spec, gh, store, sleep_fn=lambda _: None, exec_fn=lambda *a, **kw: invoked.append(a))
    assert decision.action == "success"
    assert invoked == []
    assert store.attempts_used(spec) == 0


def test_green_ci_with_codex_p2_findings_resumes_agent_with_findings(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, codex_min_severity="P2")
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    finding = watcher.CodexFinding(
        comment_id=4884292508,
        severity="P2",
        path="scripts/ci_agent_watcher.py",
        line=699,
        title="Honor full-gate mode for workflow-job callbacks",
        body="Ignore job-level failures unless fast-fail is enabled.",
        commit_id=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/pull/83#discussion_r4884292508",
    )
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
        codex_state=watcher.CodexReviewState(
            commit_sha=spec.commit_sha,
            status="completed",
            has_any_findings=True,
            has_unresolved_findings=True,
            findings=(finding,),
        ),
    )
    executed: list[list[str]] = []
    decision = watcher.watch_run(
        spec,
        gh,
        store,
        sleep_fn=lambda _: None,
        exec_fn=lambda cmd, cwd=None, check=False: (executed.append(list(cmd)) or _FakeProc(0)),
    )
    assert decision.action == "resumed"
    assert len(executed) == 1
    assert "do NOT comment '@codex review'" in executed[0][-1]
    report = pathlib.Path(decision.report_path).read_text(encoding="utf-8")
    assert "## Unresolved Codex Review Findings" in report
    assert "[P2] Honor full-gate mode for workflow-job callbacks" in report


def test_parse_codex_state_and_inline_findings_matches_real_github_format():
    sha = "c9d68ae58ae4a46a1700109cb6a826375874b013"
    issue_comments = [
        {
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "body": (
                "<!-- codex-pull-request-review-summary -->\n"
                f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{sha}","has_any_findings":true,'
                '"has_unresolved_findings":true,"status":"completed"},"security_review":{"commit_sha":null}} -->'
            ),
        }
    ]
    review_comments = [
        {
            "id": 1234,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/ci_agent_watcher.py",
            "line": 699,
            "original_commit_id": sha,
            "body": (
                "**<sub><sub>![P1 Badge](https://img.shields.io/badge/P1-orange?style=flat)</sub></sub>  "
                "Bind webhook callbacks to the configured run**\n\n"
                "Reject events outside the configured run.\n\n"
                "<!-- codex-code-review-finding:v1 -->"
            ),
        },
        {
            "id": 1235,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "scripts/ci_agent_watcher.py",
            "line": 10,
            "original_commit_id": sha,
            "body": (
                "**<sub><sub>![P3 Badge](https://img.shields.io/badge/P3-blue?style=flat)</sub></sub>  "
                "Minor nit**\n\n<!-- codex-code-review-finding:v1 -->"
            ),
        },
    ]
    state = watcher.parse_codex_state_from_comments(issue_comments, review_comments, sha)
    assert state.is_completed is True
    assert state.has_unresolved_findings is True
    assert len(state.findings) == 2
    # At min_severity P2, P1 blocks and P3 does not
    blocking_p2 = state.blocking_findings("P2")
    assert len(blocking_p2) == 1
    assert blocking_p2[0].severity == "P1"
    assert blocking_p2[0].title == "Bind webhook callbacks to the configured run"


def test_deduplication_prevents_double_resume_and_respects_budget(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, fast_fail=True, max_attempts=3)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    failed_snap = watcher.RunSnapshot(
        run_id=999111,
        status="in_progress",
        conclusion="",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
        jobs=(watcher.JobStatus(name="lint", status="completed", conclusion="failure", database_id=101),),
    )
    gh = _FakeGitHub([failed_snap], pr_head_sha=spec.commit_sha, local_head_sha=spec.commit_sha)
    executed: list[list[str]] = []

    def _fake_exec(cmd, cwd=None, check=False):
        executed.append(list(cmd))
        return _FakeProc(0)

    d1 = watcher.evaluate_and_act(spec, failed_snap, gh, store, trigger_mode="fast_fail", exec_fn=_fake_exec)
    assert d1.action == "resumed"
    assert store.attempts_used(spec) == 1

    # Duplicate delivery (or subsequent workflow_run.completed for same run/SHA) is deduplicated!
    d2 = watcher.evaluate_and_act(spec, failed_snap, gh, store, trigger_mode="webhook:workflow_run", exec_fn=_fake_exec)
    assert d2.action == "skipped_duplicate"
    assert store.attempts_used(spec) == 1
    assert len(executed) == 1


def test_webhook_honors_full_gate_and_run_id_binding(tmp_path: pathlib.Path):
    spec_full = _base_spec(tmp_path, fast_fail=False, run_id=888)
    store = watcher.WatcherStateStore(spec_full.resolved_state_dir())
    gh = _FakeGitHub(
        [
            watcher.RunSnapshot(
                run_id=888,
                status="completed",
                conclusion="failure",
                head_sha=spec_full.commit_sha,
                url="https://github.com/TBS093A/xgpu-backend/actions/runs/888",
            )
        ],
        pr_head_sha=spec_full.commit_sha,
        local_head_sha=spec_full.commit_sha,
    )

    # 1) workflow_job failure in full-gate mode MUST be ignored (Codex P2 #1)
    job_evt = {
        "action": "completed",
        "workflow_job": {
            "id": 555,
            "run_id": 888,
            "name": "lint",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": spec_full.commit_sha,
        },
    }
    d_ignored = watcher.dispatch_webhook_event(spec_full, job_evt, gh, store)
    assert d_ignored.action == "ignored"

    # 2) Event for a DIFFERENT run_id on the same commit MUST be rejected (Codex P2 #2)
    other_run_evt = {
        "action": "completed",
        "workflow_run": {
            "id": 777777,
            "status": "completed",
            "conclusion": "failure",
            "head_sha": spec_full.commit_sha,
            "html_url": "https://github.com/TBS093A/xgpu-backend/actions/runs/777777",
        },
    }
    d_other = watcher.dispatch_webhook_event(spec_full, other_run_evt, gh, store)
    assert d_other.action == "skipped_other_run"


def test_rewrite_detached_argv_resolves_relative_workdir_and_pins_run_id(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, run_id=123456, workdir=str(tmp_path / "worktree"))
    rewritten = watcher.rewrite_detached_argv(
        ["watch", "--detach", "--workdir", "worktree", "--repo", spec.repo, "--pr", "83"],
        spec,
    )
    assert "--detach" not in rewritten
    idx = rewritten.index("--workdir")
    assert rewritten[idx + 1] == str(tmp_path / "worktree")
    r_idx = rewritten.index("--run-id")
    assert rewritten[r_idx + 1] == "123456"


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

    gh_stale_pr = _FakeGitHub([failed_snap], pr_head_sha="b" * 40, local_head_sha=spec.commit_sha)
    assert watcher.evaluate_and_act(spec, failed_snap, gh_stale_pr, store, trigger_mode="full_gate").action == "skipped_stale"

    gh_stale_local = _FakeGitHub([failed_snap], pr_head_sha=spec.commit_sha, local_head_sha="c" * 40)
    assert watcher.evaluate_and_act(spec, failed_snap, gh_stale_local, store, trigger_mode="full_gate").action == "skipped_stale"


def test_resolved_codex_threads_and_clean_summary_are_filtered_out():
    sha = "d" * 40
    issue_resolved = [
        {
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "body": (
                f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{sha}","has_any_findings":true,'
                '"has_unresolved_findings":false,"status":"completed"}} -->'
            ),
        }
    ]
    issue_partial = [
        {
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "body": (
                f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{sha}","has_any_findings":true,'
                '"has_unresolved_findings":true,"status":"completed"}} -->'
            ),
        }
    ]
    review_comments = [
        {
            "id": 1001,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "a.py",
            "line": 10,
            "original_commit_id": sha,
            "body": "**<sub><sub>![P1 Badge](x)</sub></sub>  Resolved bug**\n\n<!-- codex-code-review-finding:v1 -->",
        },
        {
            "id": 1002,
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "path": "b.py",
            "line": 20,
            "original_commit_id": sha,
            "body": "**<sub><sub>![P2 Badge](x)</sub></sub>  Open bug**\n\n<!-- codex-code-review-finding:v1 -->",
        },
    ]

    # When summary explicitly says has_unresolved_findings=false, zero blocking findings remain
    clean_state = watcher.parse_codex_state_from_comments(issue_resolved, review_comments, sha)
    assert clean_state.blocking_findings("P2") == ()

    # When partially resolved, resolved_comment_ids filters out thread 1001 and keeps 1002
    partial_state = watcher.parse_codex_state_from_comments(
        issue_partial, review_comments, sha, resolved_comment_ids={1001}
    )
    blocking = partial_state.blocking_findings("P2")
    assert [f.comment_id for f in blocking] == [1002]


def test_codex_pending_timeout_does_not_report_success(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, codex_wait_seconds=0)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    green_snap = watcher.RunSnapshot(
        run_id=999111,
        status="completed",
        conclusion="success",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
    )
    gh = _FakeGitHub(
        [green_snap],
        pr_head_sha=spec.commit_sha,
        local_head_sha=spec.commit_sha,
        codex_state=watcher.CodexReviewState(commit_sha=spec.commit_sha, status="pending"),
    )
    decision = watcher.evaluate_and_act(spec, green_snap, gh, store, trigger_mode="full_gate", sleep_fn=lambda _: None)
    assert decision.action == "codex_pending"
    assert store.attempts_used(spec) == 0


def test_freshness_rechecked_after_codex_wait_prevents_stale_resume(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, codex_wait_seconds=1)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    green_snap = watcher.RunSnapshot(
        run_id=999111,
        status="completed",
        conclusion="success",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
    )
    finding = watcher.CodexFinding(
        comment_id=501,
        severity="P1",
        path="x.py",
        line=5,
        title="Important issue",
        body="Fix this",
        commit_id=spec.commit_sha,
    )

    class _MovingPRGitHub(_FakeGitHub):
        def get_codex_review_state(self, repo: str, pr_number: int, commit_sha: str):
            # Simulate PR advancing to a new commit while polling Codex Review
            self.pr_head_sha = "f" * 40
            return watcher.CodexReviewState(
                commit_sha=commit_sha,
                status="completed",
                has_any_findings=True,
                has_unresolved_findings=True,
                findings=(finding,),
            )

    gh = _MovingPRGitHub([green_snap], pr_head_sha=spec.commit_sha, local_head_sha=spec.commit_sha)
    executed: list = []
    decision = watcher.evaluate_and_act(
        spec,
        green_snap,
        gh,
        store,
        trigger_mode="full_gate",
        sleep_fn=lambda _: None,
        exec_fn=lambda *a, **kw: executed.append(a),
    )
    assert decision.action == "skipped_stale"
    assert executed == []


def test_parse_paginated_json_array_handles_concatenated_and_slurped_pages():
    concatenated = '[{"id": 1}, {"id": 2}]\n[{"id": 3}]'
    assert [x["id"] for x in watcher._parse_paginated_json_array(concatenated)] == [1, 2, 3]
    slurped = '[[{"id": 10}], [{"id": 20}, {"id": 30}]]'
    assert [x["id"] for x in watcher._parse_paginated_json_array(slurped)] == [10, 20, 30]


def test_busy_worktree_lock_does_not_leak_permanent_claim(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, fast_fail=True, max_attempts=2)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    failed_snap = watcher.RunSnapshot(
        run_id=999111,
        status="completed",
        conclusion="failure",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
    )
    gh = _FakeGitHub([failed_snap], pr_head_sha=spec.commit_sha, local_head_sha=spec.commit_sha)
    executed: list = []

    # Simulate another agent holding the worktree lock -> must return skipped_busy without claiming
    with store.worktree_lock() as held:
        assert held is True
        d_busy = watcher.evaluate_and_act(
            spec,
            failed_snap,
            gh,
            store,
            trigger_mode="full_gate",
            exec_fn=lambda *a, **kw: executed.append(a) or _FakeProc(0),
        )
        assert d_busy.action == "skipped_busy"
        assert store.attempts_used(spec) == 0

    # Once lock is released, subsequent delivery MUST succeed (not skipped_duplicate!)
    d_ok = watcher.evaluate_and_act(
        spec,
        failed_snap,
        gh,
        store,
        trigger_mode="full_gate",
        exec_fn=lambda *a, **kw: executed.append(a) or _FakeProc(0),
    )
    assert d_ok.action == "resumed"
    assert len(executed) == 1


def test_active_security_review_blocks_completion_until_finished():
    sha = "e" * 40
    issue_sec_running = [
        {
            "user": {"login": "chatgpt-codex-connector[bot]"},
            "body": (
                f'<!-- codex-review-state:v1 {{"code_review":{{"commit_sha":"{sha}","has_any_findings":false,'
                '"has_unresolved_findings":false,"status":"completed"},'
                f'"security_review":{{"commit_sha":"{sha}","has_any_findings":false,'
                '"has_unresolved_findings":false,"status":"in_progress"}} -->'
            ),
        }
    ]
    state = watcher.parse_codex_state_from_comments(issue_sec_running, [], sha)
    assert state.status == "completed"
    assert state.security_status == "in_progress"
    assert state.is_completed is False


def test_cli_github_client_fails_closed_when_review_comments_fetch_fails():
    class _FailingReviewClient(watcher.CliGitHubClient):
        def _run(self, cmd, *, cwd=None, check=True):
            if "/pulls/" in " ".join(cmd):
                return type("P", (), {"returncode": 1, "stdout": "", "stderr": "HTTP 503"})()
            return type("P", (), {"returncode": 0, "stdout": "[]", "stderr": ""})()

    client = _FailingReviewClient()
    state = client.get_codex_review_state("TBS093A/xgpu-backend", 84, "a" * 40)
    assert state.status == "error"
    assert state.is_completed is False


def test_worktree_lock_auto_recovers_after_owner_sigkill(tmp_path: pathlib.Path):
    import subprocess

    state_dir = tmp_path / ".xgpu-ci-watcher"
    child_code = (
        f"import importlib.util, pathlib, sys, time; "
        f"spec = importlib.util.spec_from_file_location('w', {str(_SCRIPT_PATH)!r}); "
        f"w = importlib.util.module_from_spec(spec); sys.modules['w'] = w; spec.loader.exec_module(w); "
        f"store = w.WatcherStateStore(pathlib.Path({str(state_dir)!r})); "
        f"ctx = store.worktree_lock(); locked = ctx.__enter__(); "
        f"print('LOCKED' if locked else 'FAILED', flush=True); time.sleep(60)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"
        store = watcher.WatcherStateStore(state_dir)
        # While child is alive, lock is held
        with store.worktree_lock() as held_while_alive:
            assert held_while_alive is False
        # Hard-kill child (finally never runs) -> kernel releases lock immediately
        proc.kill()
        proc.wait(timeout=5)
        with store.worktree_lock() as recovered:
            assert recovered is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_fetch_resolved_comment_ids_paginates_review_threads():
    import json

    pages = {
        None: {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cursor-page-2"},
                            "nodes": [
                                {"isResolved": True, "comments": {"nodes": [{"databaseId": 101}]}},
                                {"isResolved": False, "comments": {"nodes": [{"databaseId": 102}]}},
                            ],
                        }
                    }
                }
            }
        },
        "cursor-page-2": {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {"isResolved": True, "comments": {"nodes": [{"databaseId": 201}]}},
                            ],
                        }
                    }
                }
            }
        },
    }

    class _PagedGraphQLClient(watcher.CliGitHubClient):
        def _run(self, cmd, *, cwd=None, check=True):
            after = None
            for arg in cmd:
                if arg.startswith("after="):
                    after = arg.split("=", 1)[1]
            return type("P", (), {"returncode": 0, "stdout": json.dumps(pages[after]), "stderr": ""})()

    client = _PagedGraphQLClient()
    assert client._fetch_resolved_comment_ids("TBS093A/xgpu-backend", 84) == {101, 201}


def test_failed_resume_releases_claim_for_retry_within_budget(tmp_path: pathlib.Path):
    spec = _base_spec(tmp_path, max_attempts=3)
    store = watcher.WatcherStateStore(spec.resolved_state_dir())
    failed_snap = watcher.RunSnapshot(
        run_id=999111,
        status="completed",
        conclusion="failure",
        head_sha=spec.commit_sha,
        url="https://github.com/TBS093A/xgpu-backend/actions/runs/999111",
    )
    gh = _FakeGitHub([failed_snap], pr_head_sha=spec.commit_sha, local_head_sha=spec.commit_sha)

    # First delivery exits non-zero -> resume_error, claim released
    d1 = watcher.evaluate_and_act(
        spec, failed_snap, gh, store, trigger_mode="full_gate", exec_fn=lambda *a, **kw: _FakeProc(1)
    )
    assert d1.action == "resume_error"
    assert store.attempts_used(spec) == 1

    # Second delivery raises launch exception -> resume_error, claim released
    def _boom(*a, **kw):
        raise OSError("claude binary not found")

    d2 = watcher.evaluate_and_act(spec, failed_snap, gh, store, trigger_mode="full_gate", exec_fn=_boom)
    assert d2.action == "resume_error"
    assert store.attempts_used(spec) == 2

    # Third delivery succeeds within budget (3/3) -> resumed, claim permanently held
    d3 = watcher.evaluate_and_act(
        spec, failed_snap, gh, store, trigger_mode="full_gate", exec_fn=lambda *a, **kw: _FakeProc(0)
    )
    assert d3.action == "resumed"
    assert store.attempts_used(spec) == 3

    # Fourth delivery hits budget limit
    d4 = watcher.evaluate_and_act(
        spec, failed_snap, gh, store, trigger_mode="full_gate", exec_fn=lambda *a, **kw: _FakeProc(0)
    )
    assert d4.action == "skipped_budget"


def test_detach_defers_run_id_autodetect_to_child_process(tmp_path: pathlib.Path, monkeypatch):
    autodetect_called = []
    spawned: list[list[str]] = []

    def _boom_autodetect(*a, **kw):
        autodetect_called.append(True)
        raise AssertionError("parent --detach must not poll GitHub for run_id")

    class _DummyPopen:
        pid = 42424

        def __init__(self, cmd, **kwargs):
            spawned.append(list(cmd))

    monkeypatch.setattr(watcher, "_autodetect_run_id", _boom_autodetect)
    monkeypatch.setattr(watcher.subprocess, "Popen", _DummyPopen)

    rc = watcher.main(
        [
            "watch",
            "--detach",
            "--repo",
            "TBS093A/xgpu-backend",
            "--pr",
            "85",
            "--sha",
            "a" * 40,
            "--session-id",
            "sess-detach",
            "--workdir",
            str(tmp_path),
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert rc == 0
    assert autodetect_called == []
    assert len(spawned) == 1
    assert "--detach" not in spawned[0]
    assert "--run-id" not in spawned[0]
