# XGPU Plugin Contract v1 & Repository Boundaries (PLG01)

This document defines the minimal v1 plugin contract, API compatibility rules, repository
boundaries, and state ownership model for XGPU.

## 1. Architectural Principles

- **Small Core, Independent Plugins (A01):** `xgpu-core` (`TBS093A/xgpu-backend`) owns
  identity/authz, resource inventory, job scheduling/execution, async operations, audit trail,
  and the unified MCP catalog. Integration plugins run as **separate out-of-process services**
  in their own repositories; the API server never hot-loads arbitrary third-party code.
- **Two Extension Forms (A02):**
  1. `workload` — In-process `Workload` Strategy registered in `xgpu.workloads.base` for compute
     job types (Blender, LoRA, DDP, inference, etc.).
  2. `integration` — Out-of-process service (e.g. `xgpu-infra`, `xgpu-harness`) speaking
     versioned contracts over authenticated RPC/HTTP.
- **Single Operation Definition (A03):** Every plugin operation declares its `name`, `mode`
  (`sync`/`async`), `mutating`, `idempotent`, `default_deadline_seconds`, `required_scopes`,
  `input_schema`, and `output_schema` once. Core exposes the same typed definition to REST,
  UI, and MCP.
- **Dependencies Without Permission Inheritance (A04):** Declaring `requires` on another plugin
  (e.g. `xgpu-harness` requiring `xgpu-infra`) enforces installation order and capability
  availability only (`inherit_permissions` is hard-locked to `false`). Cross-plugin calls go
  through core with explicit project-scoped capabilities — never implicitly granting `infra:destroy`.
- **No Premature Framework (A12):** No plugin marketplace, remote arbitrary JS UI loading, or
  dynamic code injection in v1.

## 2. Repository Boundaries & Data Ownership (A05)

| Repository | Responsibility | Primary Data Owner | Core Integration |
| --- | --- | --- | --- |
| `TBS093A/xgpu-backend` (`xgpu-core`) | Identity/authz, compute inventory, scheduler, jobs, billing, audit, plugin registry, MCP gateway | `core_pg` (PostgreSQL), `object_storage` (artifacts) | Authoritative API & event outbox |
| `TBS093A/xgpu-agent` | Go node agent (`xgpu-agent`) & workload container images | Ephemeral attempt workspaces on worker host | Agent heartbeat/assignment protocol |
| `TBS093A/xgpu-frontend` | Compiled web console (dashboard, plugin & operation views) | Stateless client | Core REST & WebSocket APIs |
| `TBS093A/xgpu-helm-charts` | Kubernetes deployment manifests for control plane | Declarative Helm values | Cluster deployment |
| `TBS093A/xgpu-plugin-infra` | Host import (local-lab), Terraform/Ansible runners, K8s connector, collector profiles | `git` (intent), `terraform_backend` (tfstate/locks), `plugin_db` (workflow state) | Syncs inventory projections via versioned Core API; never writes core DB tables directly |
| `TBS093A/xgpu-plugin-harness` | Governed AI agent/bot deployments, pluggable engine adapters, sessions & tool policy | `plugin_db` (bot definitions, policies, session history) | Calls `xgpu-infra` capabilities via Core; exports `harness.*` operations to MCP |

## 3. Manifest v1 Schema (`schema_version = "1"`)

Implemented in `application_v2/xgpu/plugins/contract.py` and validated by
`application_v2/xgpu/plugins/validation.py`:

- `id`: lowercase slug (`^[a-z][a-z0-9-]{1,47}$`), globally unique across installed plugins.
- `version`: SemVer 2.0.0 string (`MAJOR.MINOR.PATCH`).
- `core_api_range`: SemVer constraint range (supports `>=`, `<=`, `>`, `<`, `==`, `!=`, `^`, `~`,
  and comma-separated AND clauses) validated against `CORE_API_VERSION`.
- `tool_namespace`: unique lowercase prefix owning all operations declared by the plugin. Every
  `operation.name` must start with `<tool_namespace>.`.
- `requires`: list of `{ plugin_id, version_range, required_capabilities, inherit_permissions: false }`.
  Validator rejects self-dependencies, missing dependencies, incompatible versions, missing
  capabilities, and dependency cycles, and computes deterministic topological install order.
- `capabilities`: named capabilities exported by the plugin with SemVer version and required scopes.
- `scopes`: exhaustive list of `<namespace>:<action>` scopes declared by the plugin. Every scope
  referenced by `capabilities` or `operations` must be declared in `scopes`.
- `operations`: typed `OperationDeclaration` list with JSON Schema `type: "object"` input/output
  contracts. Duplicate operation names within a plugin or across plugins are rejected.
- `data_ownership`: explicit declaration of state ownership and sync mechanism (A05).
- `ui` (optional, core API ≥ 2.1.0): the plugin's own section of the XGPU dashboard, see §3.1.

### 3.1 Dashboard section (`ui`)

Implemented in `application_v2/xgpu/plugins/ui.py`, returned by `GET /plugins` (`items[].ui`) and
rendered by the dashboard (xgpu-frontend `src/components/dashboard/plugins`). It is **data, never
code**: no plugin JavaScript runs in the browser (A01). Every node names one of the dashboard's own
components, and every operation a page can run must be declared by the same manifest
(`UNDECLARED_UI_OPERATION` otherwise), so pages inherit the operations' scopes, approvals and audit.

```json
"ui": {
  "accent": "#8e44d6",
  "icon": "fa-server",
  "sections": [{
    "label": "Infrastructure",
    "pages": [{
      "id": "machines", "label": "Machines", "icon": "fa-server", "lead": "Hosts discovered per site.",
      "layout": [
        {"type": "operation_table", "props": {
          "operation": "infra.list_machines", "items": "items",
          "columns": [{"key": "name"}, {"key": "site"}, {"key": "online", "format": "bool"}],
          "row_actions": [{"operation": "infra.destroy_machine", "label": "Destroy",
                           "input": {"external_uid": "{{row.external_uid}}"}, "confirm": true}]}}
      ]
    }]
  }]
}
```

- `accent`: `#rrggbb`; the dashboard draws the plugin's navigation, headers, buttons and focus in it
  (core pages stay XGPU green).
- `icon`, page `icon`: Font Awesome names (`fa-*`).
- `sections` (1–3) of `pages` (1–12 each); page `id`s are unique slugs and become dashboard views
  `plugin:<plugin id>:<page id>`.
- Node `type` is one of: `stack`, `grid`, `text`, `markdown`, `callout`, `stat`, `operation_table`,
  `operation_result`, `operation_form`, `operation_button`, `operation_history`. Unknown types are
  rejected. At most 200 nodes, 6 levels deep, 8 KiB of props per node.
- Templates in `input` (`{{row.<key>}}`, `{{project_id}}`) are substituted by the dashboard; they are
  plain string replacements, not expressions.

## 4. API Compatibility Policy

- Core exposes `CORE_API_VERSION` (currently `2.1.0`).
- **MAJOR** bump: breaking changes to manifest schema, capability RPC envelope, or core API.
- **MINOR** bump: backward-compatible additions (new optional fields, new core endpoints).
- **PATCH** bump: bug fixes without contract changes.
- Plugins pin `core_api_range` (typically `>=2.0.0,<3.0.0`); registration is rejected whenever
  the running core version falls outside that range.

## 5. Reference Examples & Test Plugin

- `docs/plugins/examples/xgpu-infra.manifest.json`
- `docs/plugins/examples/xgpu-harness.manifest.json`
- `docs/plugins/examples/xgpu-test-echo.manifest.json`
- Terraform-free in-memory test plugin: `xgpu.plugins.testing.InMemoryTestPlugin`
