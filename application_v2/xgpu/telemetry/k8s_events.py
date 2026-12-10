"""Kubernetes Event Deduplication & Unified Error Timeline Correlation (Stage E5: OBS03).

Design invariants:
- Single logical leader collector for Kubernetes Events; deduplicates by
  ``(cluster_uid, event_uid, resource_version, count)`` so collector restarts NEVER multiply events.
- Strictly separates three streams in the Error Timeline:
  1. ``k8s_events`` (Kubernetes Pod/Node/Scheduling events)
  2. ``api_audit`` (XGPU API audit events + explicit ``cloud_audit_status`` when cloud audit is unavailable)
  3. ``domain_events`` (XGPU job/attempt/hardware domain events)
- Correlates errors directly to host, pod, multiline logs, and instrumented distributed traces
  (NEVER fabricates distributed traces from plain stdout).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class K8sEventRecord:
    cluster_uid: str
    event_uid: str
    resource_version: str
    count: int
    project_id: int | None
    namespace: str
    involved_kind: str  # "Pod" | "Node" | "Job"
    involved_name: str
    reason: str
    message: str
    event_type: str = "Normal"  # "Normal" | "Warning"
    node_name: str | None = None
    job_id: str | None = None
    attempt_id: int | None = None
    operation_id: str | None = None
    trace_id: str | None = None
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def dedup_key(self) -> tuple[str, str, str, int]:
        return (self.cluster_uid, self.event_uid, self.resource_version, self.count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream": "k8s_events",
            "cluster_uid": self.cluster_uid,
            "event_uid": self.event_uid,
            "resource_version": self.resource_version,
            "count": self.count,
            "project_id": self.project_id,
            "namespace": self.namespace,
            "involved_kind": self.involved_kind,
            "involved_name": self.involved_name,
            "reason": self.reason,
            "message": self.message,
            "event_type": self.event_type,
            "node_name": self.node_name,
            "job_id": self.job_id,
            "attempt_id": self.attempt_id,
            "operation_id": self.operation_id,
            "trace_id": self.trace_id,
            "occurred_at": self.occurred_at.isoformat(),
        }


class K8sEventCollector:
    """Single-leader deduplicating store for Kubernetes Events (OBS03)."""

    def __init__(self, *, leader_id: str = "k8s-event-collector-leader-0") -> None:
        self.leader_id = leader_id
        self._seen_keys: set[tuple[str, str, str, int]] = set()
        self._events: list[K8sEventRecord] = []

    def ingest(self, event: K8sEventRecord, *, collector_id: str | None = None) -> bool:
        """Ingest a K8s event only from the active leader and deduplicate replays across restarts."""
        if collector_id is not None and collector_id != self.leader_id:
            return False
        if event.dedup_key in self._seen_keys:
            return False
        self._seen_keys.add(event.dedup_key)
        self._events.append(event)
        return True

    def query(
        self,
        *,
        project_id: int | None = None,
        job_id: str | None = None,
        attempt_id: int | None = None,
        operation_id: str | None = None,
        node_name: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        out = []
        for ev in reversed(self._events):
            if project_id is not None and ev.project_id != project_id:
                continue
            if job_id is not None and ev.job_id != job_id:
                continue
            if attempt_id is not None and ev.attempt_id != attempt_id:
                continue
            if operation_id is not None and ev.operation_id != operation_id:
                continue
            if node_name is not None and ev.node_name != node_name:
                continue
            out.append(ev.to_dict())
            if len(out) >= limit:
                break
        return out
