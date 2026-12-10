# Runtime Trust Boundaries, Policy Broker, and Sandbox Supervision (Stage Q2: SEC03, SEC04, SEC06)

## Architecture Overview

Stage Q2 introduces deterministic, non-LLM-dependent security primitives under `xgpu/security/` enforcing defense-in-depth across REST, UI, MCP, and plugin executors:

1. **Egress & Target Scope Isolation (`SEC03`, `xgpu/security/egress.py`)**:
   - Deny-by-default `EgressPolicy` with separate channels: `TARGET`, `MODEL_BROKER`, and `PLATFORM_SERVICE`.
   - Unconditionally blocks cloud IMDS metadata endpoints (`169.254.169.254`, `169.254.170.2`, `metadata.google.internal`, `fd00:ec2::254`, link-local ranges) and control-plane management hosts.
   - Validates DNS resolution at initial lookup, on every HTTP redirect (`validate_redirect`), and at connect time (`validate_connect_ip`) to block SSRF redirects and DNS rebinding (`CI05`).

2. **Project/Operation-Scoped Secret Broker (`SEC03`, `xgpu/security/secrets_broker.py`)**:
   - `SecretBroker` binds each `ScopedSecretGrant` to `(project_id, operation_id, allowed_channels)`.
   - Redacts all brokered secret values (including synthetic canary secrets) from logs, traces, and UI responses, and blocks exfiltration onto unapproved channels or foreign sinks (`CI06`).

3. **Deterministic ToolPolicyBroker & Digest-Bound Approvals (`SEC04`, `xgpu/security/policy_broker.py`)**:
   - Shared across both REST (`POST /plugins/operations`) and MCP (`POST /mcp` -> `tools/call`) via `xgpu/plugins/operations.py:submit_operation`.
   - Re-evaluates live scopes and project boundaries on every call (revoking a token immediately invalidates cached `tools/list` results, `CI07`/`CI08`).
   - High-risk operations (`approval_required=True`) require a single-use `ApprovalGrant` issued via `POST /plugins/approvals` whose SHA-256 `ApprovalDigest` binds `(plugin_id, operation_name, project_id, input_payload, target_revision, artifact_digest)` — mutating any target or digest invalidates the approval (`CI08`).
   - Untrusted content (repo README, logs, scan reports) is strictly inert data and cannot bypass deterministic authorization (`CI09`).

4. **Sandbox Profile Enforcement & Out-of-Band Executor Supervision (`SEC06`, `xgpu/security/sandbox.py`)**:
   - `validate_sandbox_request` rejects container runtime sockets (`/var/run/docker.sock`, `containerd.sock`), `privileged=True`, host PID/net/IPC namespaces, root UID, writable rootfs, dangerous capabilities, unauthorized host mounts, and Kubernetes admin `kubeconfig`/ServiceAccount mounts (`CI10`, `CI11`).
   - `ExecutorSupervisor` runs outside the model process, provides an emergency kill switch and restart cleanup, verifies zero orphan descendants, and emits a `CRITICAL` `executor_cleanup_failure` alarm whenever cleanup fails (`CI12`).
