# Async CI Callbacks for Coding Agents (Claude Code Opus & Gemini CLI)

End the agent turn right after `git push` and resume its exact session **only when `pre-merge` fails**, using a compact failure bundle (`gate-results.json` + bounded `gh run view --log-failed` tail).

## 1. Zero-Server Detached Watcher (Recommended Start)

Spawned outside the agent turn right after pushing a PR commit:

### Claude Code CLI (Opus / Opus 5.5)
```bash
python3 scripts/ci_agent_watcher.py watch --detach \
  --repo TBS093A/xgpu-backend \
  --pr 82 \
  --sha "$(git rev-parse HEAD)" \
  --session-id "$CLAUDE_SESSION_ID" \
  --workdir "$PWD" \
  --provider claude \
  --model "${CLAUDE_MODEL:-opus}" \
  --permission-mode acceptEdits \
  --max-attempts 3
```

To pin an explicit model version (e.g. `claude-opus-5-5` or `claude-opus-4-6`), pass `--model claude-opus-5-5` or export `CLAUDE_MODEL=claude-opus-5-5`.

> **Important:** The watcher always uses explicit `claude --resume <SESSION_ID>` (never `--continue`), preventing cross-session contamination across parallel PR worktrees.

### Gemini CLI
```bash
python3 scripts/ci_agent_watcher.py watch --detach \
  --repo TBS093A/xgpu-backend \
  --pr 82 \
  --sha "$(git rev-parse HEAD)" \
  --session-id "$GEMINI_SESSION_ID" \
  --workdir "$PWD" \
  --provider gemini \
  --max-attempts 3
```

## 2. Fast-Fail Mode vs. Full-Gate Mode

- **Default (full-gate)**: waits until `pre-merge` completes so the agent receives every failing gate (`lint`, `pytest`, `semgrep`, `trivy`) in a single resume turn.
- **`--fast-fail`**: wakes the agent immediately when the first job fails (e.g. `lint` in 10s or `tests (pytest)` while `image` is still building).

## 3. GitHub Webhook (`workflow_run` / `workflow_job`) Mode

Pipe a GitHub `workflow_run.completed` or `workflow_job.completed` webhook JSON payload into `handle-event`:

```bash
python3 scripts/ci_agent_watcher.py handle-event \
  --event-file webhook-payload.json \
  --repo TBS093A/xgpu-backend \
  --pr 82 \
  --sha "$EXPECTED_SHA" \
  --session-id "$CLAUDE_SESSION_ID" \
  --workdir /path/to/pr-82-worktree \
  --provider claude \
  --model "${CLAUDE_MODEL:-opus}"
```

## 4. Safety Guardrails Built In

1. **Stale-SHA check**: compares the failed run's `headSha` against the current GitHub PR head SHA (`gh pr view`) and skips superseded/cancelled runs.
2. **Local worktree check**: verifies `git -C <workdir> rev-parse HEAD == expected SHA` before resuming so the agent never edits the wrong branch. Pair parallel PRs with `git worktree add`.
3. **Retry budget (`--max-attempts`)**: stops after N automated resumes (default `3`) to prevent infinite loops on infra outages.
4. **Compact failure bundle**: merges `pre-merge-gate-results` (`gate-results.json`) with a bounded tail of failed logs and writes `.xgpu-ci-watcher/reports/pr-<N>-run-<ID>-<SHA>.md`.
