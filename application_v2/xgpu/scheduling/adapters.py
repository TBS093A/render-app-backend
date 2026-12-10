"""Execution-backend adapters for PlacementConstraints & ResourceRequest (S03).

Keeps domain placement policies decoupled from concrete runtimes:
- ``AgentPoolPlacementAdapter`` maps constraints to XGPU's native agent-pool scheduler.
- ``KubernetesPlacementAdapter`` translates the same value objects into a Kubernetes pod
  scheduling spec (nodeSelector, tolerations, resource requests/limits) for K8s pools (A06).
"""

from __future__ import annotations

from typing import Any, Protocol

from xgpu.scheduling.resources import ResourceRequest
from xgpu.scheduling.selectors import PlacementConstraints


class PlacementBackendAdapter(Protocol):
    """Port translating canonical placement constraints into backend-specific scheduling directives."""

    backend_name: str

    def translate(self, placement: PlacementConstraints, req: ResourceRequest) -> dict[str, Any]: ...


class AgentPoolPlacementAdapter:
    """Adapter for XGPU's native agent-based compute pools."""

    backend_name = "agent-pool"

    def translate(self, placement: PlacementConstraints, req: ResourceRequest) -> dict[str, Any]:
        effective = placement.effective_requirements(req)
        return {
            "backend": self.backend_name,
            "pool_order": placement.pool_attempt_order(),
            "region": placement.region,
            "workload_kind": placement.workload_kind.value if placement.workload_kind else None,
            "node_selector": dict(placement.node_selector),
            "tolerations": [t.to_dict() for t in placement.tolerations],
            "requirements": effective.to_wire(),
        }


class KubernetesPlacementAdapter:
    """Adapter translating PlacementConstraints into Kubernetes PodSpec scheduling fields."""

    backend_name = "kubernetes"

    def translate(self, placement: PlacementConstraints, req: ResourceRequest) -> dict[str, Any]:
        effective = placement.effective_requirements(req)
        node_selector = dict(placement.node_selector)
        if placement.pool:
            node_selector["xgpu.io/pool"] = placement.pool
        if placement.region:
            node_selector["topology.kubernetes.io/region"] = placement.region
        if placement.workload_kind:
            node_selector["xgpu.io/workload-kind"] = placement.workload_kind.value
        if effective.accelerator_vendor:
            node_selector["xgpu.io/gpu-vendor"] = effective.accelerator_vendor
        if len(effective.accelerator_models) == 1:
            node_selector["xgpu.io/gpu-model"] = effective.accelerator_models[0]

        tolerations = [
            {
                "key": t.key,
                "operator": t.operator,
                **({"value": t.value} if t.value is not None else {}),
                **({"effect": t.effect.value} if t.effect is not None else {}),
            }
            for t in placement.tolerations
        ]
        resources: dict[str, str] = {}
        if effective.cpu_cores > 0:
            resources["cpu"] = f"{effective.cpu_cores:g}"
        if effective.ram_mb > 0:
            resources["memory"] = f"{effective.ram_mb}Mi"
        if effective.effective_gpu_count > 0:
            vendor = effective.accelerator_vendor or "nvidia"
            resources[f"{vendor}.com/gpu"] = str(effective.effective_gpu_count)

        return {
            "backend": self.backend_name,
            "nodeSelector": node_selector,
            "tolerations": tolerations,
            "resources": {"requests": resources, "limits": dict(resources)},
        }
