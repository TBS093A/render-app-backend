# ART01: Security Harness Threat Model & Candidate SHA Audit Framework

**Stage**: A0 (Artex Decision Gate)
**Status**: Baseline Audit Specification & Threat Model
**Scope**: Candidate security/pentest harnesses (`ARTEX community`, `PentAGI`, `Strix`) prior to any lab or production deployment.

## 1. Audit Scope & Pinning Rules

Every candidate engine evaluated under `ART01` MUST be pinned to an **immutable 40-character Git commit SHA** and processed through the Stage Q3 Quarantine Scanner (`SEC07`) before any execution:

| Candidate | Evaluation Target | License Check Gate | Pinning Requirement |
| --- | --- | --- | --- |
| **ARTEX community** | Upstream repo & release tarball | Verify OSI/permissive vs copyleft obligations before copying | Full 40-char commit SHA + SBOM digest |
| **PentAGI** | Upstream repo + Docker/compose stack | Verify license compatibility with XGPU plugin boundary | Full 40-char commit SHA + image `@sha256` |
| **Strix** | Upstream repo + agent/tool scripts | Verify redistribution & modification rights | Full 40-char commit SHA + lockfile digest |

> [!IMPORTANT]
> Documentation review is **only a starting point**, never a substitute for source & runtime audit. No upstream component is labelled a "backdoor" without reproducible evidence; unknown network egress is classified under **Suspicions / Unverified Areas** until captured in the isolated synthetic-secret lab.

## 2. Attack Surface & Trust Boundary Map

1. **Data & Secret Flow**: LLM prompts, target scan outputs, credentials, and findings MUST flow exclusively through XGPU's `SecretBroker` (`SEC03`) and `ToolPolicyBroker` (`SEC04`). Production secrets MUST NEVER enter the evaluation lab (synthetic canary secrets only).
2. **Network & Egress**: Deny-by-default via `EgressGuard` (`SEC03`). Separate channels for:
   - Authorized engagement target(s)
   - Dedicated LLM/model broker
   - Zero access to cloud IMDS (`169.254.169.254`, `metadata.google.internal`) or XGPU control plane.
3. **Installers & Dependencies**: Checked via `SEC07` (`curl|sh`, postinstall hooks, lockfile SCA, SBOM generation). Untrusted repo CI workflows are NEVER run in trusted CI.
4. **External Telemetry & Auto-Updates**: Outbound analytics, crash reporting, and auto-update mechanisms must be disabled or blocked at the egress boundary.
5. **Shell Execution & Host Isolation**: Risky pentest tooling runs under `HIGH_RISK_TOOL_VM_PROFILE` (`SEC06`: dedicated VM boundary, zero host Docker socket, zero K8s admin credentials, out-of-band `ExecutorSupervisor` kill switch).

## 3. Finding Classification Protocol

Every candidate audit report MUST separate findings into three explicit buckets:

1. **Confirmed Issues (with reproducible evidence)**: Exact file/line, commit SHA, PoC output, severity, and concrete remediation or rejection decision.
2. **Suspicions / Risk Hypotheses**: Unconfirmed anomalies (e.g., undocumented outbound domain or opaque binary helper) requiring isolated packet-capture verification.
3. **Unverified Areas**: Explicitly listed subsystems (e.g., compiled binaries without source, unsupported languages, dynamic runtime downloads) that automatically trigger `ScanStatus.PARTIAL` under `SEC07` and block automatic promotion under `SEC08`.

## 4. Isolated Lab Execution Preconditions

Before running any candidate engine in the lab:
- `SEC03` (`EgressGuard` + `SecretBroker` with canary tokens) enabled.
- `SEC04` (`ToolPolicyBroker` + digest-bound approvals) active on REST & MCP.
- `SEC06` (`HIGH_RISK_TOOL_VM_PROFILE` + out-of-band `ExecutorSupervisor` kill switch) enforced.
- `SEC07`/`SEC08` (`SourceSnapshot` + `ScanRun` + scoped `AdmissionDecision`) recorded.
