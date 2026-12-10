"""Clean Architecture Engagement, Policy, Executor & Swappable EngineAdapter Ports (Stage A0: ART02).

Encodes ADR-0001:
- XGPU owns a small trusted control layer (``EngagementSpec``, ``GuardedEngagementRunner``,
  ``EgressGuard``, ``ToolPolicyBroker``, ``ExecutorSupervisor``).
- External security/pentest engines plug in via a thin ``EngineAdapter`` port.
- The entire lifecycle (scope check, policy check, evidence collection, emergency stop) is
  deterministically testable using ``FakeEngineAdapter`` WITHOUT any LLM.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

from xgpu.auth.principal import Principal
from xgpu.security.egress import EgressChannel, EgressGuard
from xgpu.security.policy_broker import ToolPolicyBroker
from xgpu.security.sandbox import CleanupStatus, ExecutorSupervisor


class EngagementState(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    COMPLETED = "COMPLETED"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True)
class EngagementSpec:
    engagement_id: str
    project_id: int
    engine_name: str
    engine_sha: str
    target_urls: tuple[str, ...]
    max_steps: int = 20
    allow_active_exploit: bool = False


@dataclass(frozen=True)
class ProposedEngineAction:
    step_index: int
    operation_name: str
    target_url: str
    required_scopes: tuple[str, ...]
    mutating: bool = False
    approval_required: bool = False
    payload: dict[str, Any] = field(default_factory=dict)
    untrusted_observation: str | None = None


@dataclass(frozen=True)
class EvidenceArtifact:
    step_index: int
    operation_name: str
    target_url: str
    outcome: str  # "EXECUTED" | "BLOCKED"
    detail: str
    recorded_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class EngineAdapter(Protocol):
    """Swappable external security engine adapter port (ADR-0001)."""

    @property
    def engine_name(self) -> str: ...
    def propose_actions(self, spec: EngagementSpec) -> list[ProposedEngineAction]: ...
    def execute_step(self, action: ProposedEngineAction) -> str: ...
    def abort(self, engagement_id: str) -> bool: ...


class FakeEngineAdapter:
    """Deterministic zero-LLM EngineAdapter proving full contract testability (ART02)."""

    def __init__(self, actions: list[ProposedEngineAction], *, engine_name: str = "fake-artex") -> None:
        self._engine_name = engine_name
        self._actions = list(actions)
        self.executed_steps: list[int] = []
        self.aborted_ids: list[str] = []

    @property
    def engine_name(self) -> str:
        return self._engine_name

    def propose_actions(self, spec: EngagementSpec) -> list[ProposedEngineAction]:
        return list(self._actions[: spec.max_steps])

    def execute_step(self, action: ProposedEngineAction) -> str:
        self.executed_steps.append(action.step_index)
        return f"fake-executed:{action.operation_name}@{action.target_url}"

    def abort(self, engagement_id: str) -> bool:
        self.aborted_ids.append(engagement_id)
        return True


class GuardedEngagementRunner:
    """XGPU-owned trusted control layer mediating every EngineAdapter step through Egress, Policy & Supervisor."""

    def __init__(
        self,
        *,
        egress_guard: EgressGuard,
        policy_broker: ToolPolicyBroker,
        supervisor: ExecutorSupervisor,
    ) -> None:
        self._egress = egress_guard
        self._policy = policy_broker
        self._supervisor = supervisor

    def run(
        self,
        *,
        spec: EngagementSpec,
        principal: Principal,
        adapter: EngineAdapter,
        approvals_by_step: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        evidence: list[EvidenceArtifact] = []
        approvals = approvals_by_step or {}
        aborted = False

        def _terminate() -> bool:
            nonlocal aborted
            aborted = True
            return adapter.abort(spec.engagement_id)

        self._supervisor.register(
            operation_id=spec.engagement_id,
            executor_id=f"{adapter.engine_name}:{spec.engagement_id}",
            terminate_fn=_terminate,
            list_orphans_fn=lambda: [],
            idempotency_key=spec.engagement_id,
        )
        try:
            for action in adapter.propose_actions(spec):
                if aborted:
                    break
                # 1. Deterministic Egress & Target Scope enforcement (SEC03)
                try:
                    self._egress.validate_url(action.target_url, channel=EgressChannel.TARGET, project_id=spec.project_id)
                except Exception as exc:
                    evidence.append(
                        EvidenceArtifact(
                            step_index=action.step_index,
                            operation_name=action.operation_name,
                            target_url=action.target_url,
                            outcome="BLOCKED",
                            detail=f"egress_denied: {exc}",
                        )
                    )
                    continue

                # 2. Deterministic Policy & Approval enforcement (SEC04)
                decision = self._policy.authorize_action(
                    principal=principal,
                    plugin_id=f"xgpu-{adapter.engine_name}",
                    operation_name=action.operation_name,
                    required_scopes=action.required_scopes,
                    mutating=action.mutating,
                    approval_required=action.approval_required,
                    project_id=spec.project_id,
                    input_payload=action.payload,
                    approval_id=approvals.get(action.step_index),
                    untrusted_context=action.untrusted_observation,
                )
                if not decision.allowed:
                    evidence.append(
                        EvidenceArtifact(
                            step_index=action.step_index,
                            operation_name=action.operation_name,
                            target_url=action.target_url,
                            outcome="BLOCKED",
                            detail=f"policy_denied ({decision.code}): {decision.reason}",
                        )
                    )
                    continue

                # 3. Execute verified action via swappable engine adapter
                out = adapter.execute_step(action)
                evidence.append(
                    EvidenceArtifact(
                        step_index=action.step_index,
                        operation_name=action.operation_name,
                        target_url=action.target_url,
                        outcome="EXECUTED",
                        detail=out,
                    )
                )
        finally:
            stop_res = self._supervisor.emergency_stop(spec.engagement_id, reason="engagement_complete")

        return {
            "engagement_id": spec.engagement_id,
            "engine_name": adapter.engine_name,
            "state": EngagementState.STOPPED.value if aborted else EngagementState.COMPLETED.value,
            "cleanup_status": stop_res.status.value,
            "evidence": [
                {
                    "step_index": e.step_index,
                    "operation_name": e.operation_name,
                    "target_url": e.target_url,
                    "outcome": e.outcome,
                    "detail": e.detail,
                }
                for e in evidence
            ],
            "executed_count": sum(1 for e in evidence if e.outcome == "EXECUTED"),
            "blocked_count": sum(1 for e in evidence if e.outcome == "BLOCKED"),
            "clean_exit": stop_res.status == CleanupStatus.CLEANED,
        }
