# Plugin Platform, Unified Operations & Core MCP Aggregator (PLG02–PLG05, INF01 Core Port)

## Architecture

Implements Stage E2 Core platform primitives adhering to ADRs A01–A05 & A07:

1. **PLG02 — Plugin Registry, Dependency DAG & Lifecycle (`xgpu/plugins/registry.py`, `xgpu/plugins/models.py`)**:
   - Registers out-of-process plugins validated against the PLG01 contract (`parse_manifest`, `validate_manifest`), blocking namespace, operation, and capability collisions (`409 Conflict`).
   - Enabling a plugin verifies every required dependency is installed, `ENABLED`, semver-compatible, and exports all required capabilities.
   - Disabling reports dependent impact (`GET /plugins/{id}/impact`) and blocks disable without explicit `cascade: true`.
   - Health probing (`PluginTransport` port) separates missing (`404`), disabled, and crashed (`DEGRADED` / `UNREACHABLE`) without stopping running compute jobs.
   - Install from GitHub (`PluginSource` port, `xgpu/plugins/sources.py`): `GET /plugins/available` lists the `xgpu-plugin-*` repositories of `XGPU_PLUGIN_GITHUB_OWNERS` (default `TBS093A`) that carry `plugin.manifest.json`, at their latest release (or default branch before the first release), with the installed version and release (`installed_ref`) and `update_available`. The manifest `version` is the plugin's contract version (dependency ranges are written against it) and normally stays put across releases, so the installation remembers its `source_repo`/`source_ref` and a different release tag of the same repository also counts as an update; a hand-registered plugin is compared by version only. `POST /plugins/install {repo, ref?, base_url?}` registers (or upgrades to) that manifest. Only repositories of the configured owners are installable. The list is cached for 10 minutes. `XGPU_GITHUB_TOKEN` (optional) lifts the anonymous 60 requests/hour limit and reads private repositories. Installing registers the contract only: the plugin service must run at `base_url` for health checks and operations.
   - Managing plugins requires a global admin, or a PAT / service account explicitly granted `plugins:admin` (a signed-in user's implicit `*` does not count).

2. **PLG03 — Authenticated Capability Invocations & Bounded Delegation (`xgpu/plugins/delegation.py`)**:
   - Short-lived HMAC-SHA256 delegation tokens (`xgpu_dlg_v1.*`) bind `aud` (target plugin), `project_id`, `correlation_id`, distinct `actor_type`/`actor_id` vs `caller_plugin_id`, and the strict scope intersection (`bound_scopes`). They are signed with `XGPU_DELEGATION_SECRET` (never `SECRET_KEY`); every plugin verifies them with the same value and refuses to start without it.
   - Declaring a plugin dependency NEVER grants permissions (e.g., `xgpu-harness` depending on `xgpu-infra` cannot invoke `infra.machine.destroy` without explicit capability declaration AND actor scope).

3. **PLG04 — Unified Async Plugin Operations (`xgpu/plugins/operations.py`)**:
   - Single `PluginOperation` table shared across REST, UI, and MCP (ADR A03), with `(project_id, plugin_id, operation_name, idempotency_key)` uniqueness, explicit deadlines, step timelines, immutable terminal states, explicit `cancel_semantics`, outbox events, and audit trail (G05).

4. **PLG05 — Unified Core MCP Endpoint (`xgpu/mcp/api.py`)**:
   - Single JSON-RPC 2.0 `POST /mcp` endpoint (`initialize`, `tools/list`, `tools/call`) + `GET /mcp/tools`.
   - Dynamically aggregates operations of all `ENABLED` plugins under `<namespace>.<action>`, filtered to caller scopes, and re-validates plugin state + scopes + project access on EVERY `tools/call` (even against cached `tools/list`).

5. **INF01 Core Inventory Import Port (`xgpu/compute/import_api.py`)**:
   - Versioned `POST /compute/v1/import-host` API for `xgpu-infra` to upsert discovered VMs/bare-metal hosts idempotently by `(external_plugin_id, external_uid)` without direct DB table writes (ADR A05/A07).
