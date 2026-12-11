# Async CI & Codex Review Callbacks for Coding Agents (Claude Code Opus & Gemini CLI)

End the agent turn right after `git push` and resume its exact session **only when `pre-merge` fails OR GitHub Codex Review (`chatgpt-codex-connector[bot]`) reports unresolved findings** at or above `--codex-min-severity` (default `P2`: blocks on `P0`/`P1`/`P2`).

## 1. Zero-Server Detached Watcher (Recommended Start)

### Claude Code CLI (Opus / Opus 5.5)
```bash
python3 scripts/ci_agent_watcher.py watch --detach \
  --repo TBS093A/xgpu-backend \
  --pr 84 \
  --sha "$(git rev-parse HEAD)" \
  --session-id "$CLAUDE_SESSION_ID" \
  --workdir "$PWD" \
  --provider claude \
  --model "${CLAUDE_MODEL:-opus}" \
  --permission-mode acceptEdits \
  --codex-min-severity P2 \
  --max-attempts 3
```

To pin an explicit model version (e.g. `claude-opus-5-5` or `claude-opus-4-6`), pass `--model claude-opus-5-5` or export `CLAUDE_MODEL=claude-opus-5-5`.

### Gemini CLI
```bash
python3 scripts/ci_agent_watcher.py watch --detach \
  --repo TBS093A/xgpu-backend \
  --pr 84 \
  --sha "$(git rev-parse HEAD)" \
  --session-id "$GEMINI_SESSION_ID" \
  --workdir "$PWD" \
  --provider gemini \
  --codex-min-severity P2 \
  --max-attempts 3
```

## 2. Standalone Codex Review Gate (`check-codex`)

Check whether `chatgpt-codex-connector[bot]` completed review on a commit with zero blocking findings (`0` = clean, `1` = unresolved findings, `2` = still pending):

```bash
python3 scripts/ci_agent_watcher.py check-codex \
  --repo TBS093A/xgpu-backend \
  --pr 84 \
  --sha "$(git rev-parse HEAD)" \
  --min-severity P2 \
  --wait-seconds 300
```

> After fixing Codex findings and pushing a new commit, comment `@codex review` on the PR to trigger a fresh Codex review on the updated SHA.

## 3. Fast-Fail Mode vs. Full-Gate Mode

- **Default (full-gate)**: waits until `pre-merge` finishes and ignores `workflow_job.completed` webhooks so all gate failures and Codex findings are batched into one turn.
- **`--fast-fail`**: wakes the agent immediately on the first failed job (e.g. `lint` in 10s).

## 4. Built-in Guardrails

1. **Run-ID binding**: webhook callbacks outside the configured `--run-id` are ignored (`skipped_other_run`).
2. **Stale-SHA & local-HEAD check**: compares run SHA against PR head SHA and local `git rev-parse HEAD`.
3. **Atomic claim deduplication & worktree lock**: `O_CREAT|O_EXCL` claim files prevent duplicate deliveries or overlapping job/run events from double-resuming or starting concurrent agents in the same worktree.
4. **Codex Review enforcement**: parses `<!-- codex-review-state:v1 {...} -->` and inline `<!-- codex-code-review-finding:v1 -->` badges (`P0`–`P3`), resuming the agent even when CI is green if blocking findings exist.
5. **Retry budget (`--max-attempts`)**: caps automated resume loops (default `3`).
