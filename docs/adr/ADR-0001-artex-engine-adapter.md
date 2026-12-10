# ADR-0001: Security Harness Integration Architecture — XGPU Control Ports + Swappable EngineAdapter (ART02)

**Date**: 2026-12-10
**Stage**: A0 (`ART02`)
**Status**: Accepted

## Context

XGPU needs to support controlled security engagements (`xgpu-artex`, Stage A1) and defensive incident response (`Pod-Artex`, Stage A2) without coupling Core to a single upstream security harness or trusting an LLM-driven engine as a security boundary.

## Options Evaluated

| Criterion | Option 1: Direct Upstream Wrapper (Tight Coupling) | Option 2: Full Custom Harness Rewrite | Option 3 (Selected): XGPU Control Ports + Swappable `EngineAdapter` (Narrow Fork Only If Needed) |
| --- | --- | --- | --- |
| **Maintenance Cost** | Low initially, high on upstream breaking changes | Very high (rebuilding orchestration & tooling) | Low–Moderate; small stable XGPU control layer |
| **Trust Surface** | Large; upstream engine mediates tools/egress directly | Smallest, but delayed delivery | Small trusted core (`EgressGuard` + `ToolPolicyBroker` + `ExecutorSupervisor`); engine stays untrusted |
| **Stop & Evidence Control** | Depends on upstream API completeness | Full | Full — kill switch & immutable evidence live in XGPU's `GuardedEngagementRunner` |
| **Zero-LLM Testability** | Poor | High | High — verified via `FakeEngineAdapter` (`xgpu/security/engine_ports.py`) |
| **License Risk** | High if upstream code is vendored | None | Isolated behind out-of-process adapter boundary |

## Decision

We adopt **Option 3: XGPU-Owned Control Ports + Swappable `EngineAdapter`**:

1. XGPU maintains a small trusted control layer owning `EngagementSpec`, `GuardedEngagementRunner`, `EgressGuard` (`SEC03`), `ToolPolicyBroker` (`SEC04`), `ExecutorSupervisor` (`SEC06`), and `AdmissionGate` (`SEC08`).
2. External engines (`ARTEX community`, `PentAGI`, `Strix`, or future engines) integrate strictly behind the `EngineAdapter` protocol (`application_v2/xgpu/security/engine_ports.py`) running outside XGPU Core.
3. A limited fork of an upstream engine is permitted **only** for specifically documented, non-workable security or stop-semantics fixes; a full rewrite requires a documented list of irremediable defects and separate estimation.
4. `xgpu-artex` shares SDK and policy primitives with `xgpu-harness` without a mandatory runtime dependency on `xgpu-harness`.

## Criteria for Reconsidering This Decision

- Upstream engine changes license to a non-compatible restriction.
- Confirmed irremediable control-plane bypass or unpatchable telemetry/exfiltration behavior during `ART01` lab audit.
- Upstream engine cannot honor out-of-band abort/cleanup within SLA.

## Verification

Deterministic contract compliance is enforced in CI via `FakeEngineAdapter` in `tests/test_budgets_and_engine_ports.py` with **zero LLM dependency**.
