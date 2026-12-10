"""Compute pool selectors, taints/tolerations and structured placement decisions (S03 + S04).

Pure immutable value objects with zero database or web framework coupling so job submission,
scheduler reconciliation, dry-run planning and execution-backend adapters share one canonical
policy model (DRY).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field, replace
from typing import Any

from xgpu.scheduling.resources import ResourceRequest


class PoolWorkloadKind(str, enum.Enum):
    """Primary workload specialization of a compute pool (S03)."""

    GENERAL = "general"
    TRAINING = "training"
    INFERENCE = "inference"
    RENDER = "render"


class PoolAccessPolicy(str, enum.Enum):
    """Access control mode of a ComputePool, independent of legacy ACLGroup (S03)."""

    OPEN = "OPEN"  # any authenticated user may target this pool (subject to node ownership/sharing)
    RESTRICTED = "RESTRICTED"  # only explicitly granted users/roles, pool owner, or admins


class TaintEffect(str, enum.Enum):
    """How an untolerated taint affects scheduling on a node/pool."""

    NO_SCHEDULE = "NoSchedule"
    PREFER_NO_SCHEDULE = "PreferNoSchedule"


class PendingReason(str, enum.Enum):
    """Structured reason why a task group cannot be placed right now (S04)."""

    NO_CAPACITY = "NO_CAPACITY"
    GPU_COUNT = "GPU_COUNT"
    QUOTA = "QUOTA"
    CREDITS = "CREDITS"
    NO_COMPATIBLE_SITE = "NO_COMPATIBLE_SITE"
    POLICY = "POLICY"
    CAPABILITY = "CAPABILITY"


@dataclass(frozen=True)
class Taint:
    """A node or pool taint restricting which workloads may land on it."""

    key: str
    value: str | None = None
    effect: TaintEffect = TaintEffect.NO_SCHEDULE

    def __post_init__(self) -> None:
        key = str(self.key).strip()
        if not key:
            raise ValueError("taint key must not be empty")
        object.__setattr__(self, "key", key)
        if self.value is not None:
            object.__setattr__(self, "value", str(self.value))
        if not isinstance(self.effect, TaintEffect):
            object.__setattr__(self, "effect", TaintEffect(str(self.effect)))

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "effect": self.effect.value}
        if self.value is not None:
            out["value"] = self.value
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Taint:
        if not isinstance(raw, dict):
            raise ValueError("taint must be an object")
        return cls(
            key=raw.get("key", ""),
            value=raw.get("value"),
            effect=TaintEffect(raw.get("effect") or TaintEffect.NO_SCHEDULE.value),
        )


@dataclass(frozen=True)
class Toleration:
    """A job toleration matching one or more node/pool taints."""

    key: str
    operator: str = "Equal"  # "Equal" | "Exists"
    value: str | None = None
    effect: TaintEffect | None = None

    def __post_init__(self) -> None:
        key = str(self.key).strip()
        op = str(self.operator or "Equal").strip()
        if op not in ("Equal", "Exists"):
            raise ValueError("toleration operator must be 'Equal' or 'Exists'")
        if not key and op != "Exists":
            raise ValueError("toleration key may only be empty when operator is 'Exists'")
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "operator", op)
        if self.value is not None:
            object.__setattr__(self, "value", str(self.value))
        if self.effect is not None and not isinstance(self.effect, TaintEffect):
            object.__setattr__(self, "effect", TaintEffect(str(self.effect)))

    def tolerates(self, taint: Taint) -> bool:
        if self.effect is not None and self.effect != taint.effect:
            return False
        if self.operator == "Exists":
            return self.key == "" or self.key == taint.key
        return self.key == taint.key and self.value == taint.value

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "operator": self.operator}
        if self.value is not None:
            out["value"] = self.value
        if self.effect is not None:
            out["effect"] = self.effect.value
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Toleration:
        if not isinstance(raw, dict):
            raise ValueError("toleration must be an object")
        raw_effect = raw.get("effect")
        return cls(
            key=raw.get("key", ""),
            operator=raw.get("operator", "Equal"),
            value=raw.get("value"),
            effect=TaintEffect(raw_effect) if raw_effect else None,
        )


def parse_taints(raw: list[dict[str, Any]] | None) -> tuple[Taint, ...]:
    """Parse stored JSON taint lists defensively."""
    out: list[Taint] = []
    for item in raw or []:
        try:
            out.append(Taint.from_dict(item))
        except (ValueError, TypeError):
            continue
    return tuple(out)


@dataclass(frozen=True)
class PlacementConstraints:
    """Declarative placement policy for a job or dry-run plan (S03).

    Independent of ACLGroup: pool access is evaluated by ComputePool's own policy, and a job
    targeting ``pool`` never falls back to another pool unless ``fallback_pools`` explicitly lists
    it.
    """

    pool: str | None = None
    fallback_pools: tuple[str, ...] = ()
    region: str | None = None
    workload_kind: PoolWorkloadKind | None = None
    node_selector: tuple[tuple[str, str], ...] = ()
    accelerator_vendor: str | None = None
    accelerator_models: tuple[str, ...] = ()
    tolerations: tuple[Toleration, ...] = ()

    def __post_init__(self) -> None:
        if self.pool is not None:
            cleaned = self.pool.strip()
            object.__setattr__(self, "pool", cleaned or None)
        if not isinstance(self.fallback_pools, tuple):
            object.__setattr__(
                self,
                "fallback_pools",
                tuple(str(p).strip() for p in self.fallback_pools if str(p).strip()),
            )
        if self.region is not None:
            cleaned_region = self.region.strip()
            object.__setattr__(self, "region", cleaned_region or None)
        if self.workload_kind is not None and not isinstance(self.workload_kind, PoolWorkloadKind):
            object.__setattr__(self, "workload_kind", PoolWorkloadKind(str(self.workload_kind).lower()))
        if not isinstance(self.node_selector, tuple):
            if isinstance(self.node_selector, dict):
                items = tuple(sorted((str(k).strip(), str(v).strip()) for k, v in self.node_selector.items()))
            else:
                items = tuple(sorted((str(k).strip(), str(v).strip()) for k, v in self.node_selector))
            object.__setattr__(self, "node_selector", items)
        if self.accelerator_vendor is not None:
            vendor = self.accelerator_vendor.strip().lower()
            object.__setattr__(self, "accelerator_vendor", vendor or None)
        if not isinstance(self.accelerator_models, tuple):
            object.__setattr__(
                self,
                "accelerator_models",
                tuple(str(m).strip() for m in self.accelerator_models if str(m).strip()),
            )
        if not isinstance(self.tolerations, tuple):
            object.__setattr__(self, "tolerations", tuple(self.tolerations))

    @property
    def is_empty(self) -> bool:
        return not any(
            [
                self.pool,
                self.fallback_pools,
                self.region,
                self.workload_kind,
                self.node_selector,
                self.accelerator_vendor,
                self.accelerator_models,
                self.tolerations,
            ]
        )

    def pool_attempt_order(self) -> list[str | None]:
        """Ordered pools to evaluate: primary first, then declared fallbacks (or [None] if unconstrained)."""
        if not self.pool:
            return [None]
        seen = {self.pool}
        order: list[str | None] = [self.pool]
        for fb in self.fallback_pools:
            if fb not in seen:
                seen.add(fb)
                order.append(fb)
        return order

    def effective_requirements(self, req: ResourceRequest) -> ResourceRequest:
        """Merge placement-level accelerator constraints with workload resource requirements."""
        vendor = req.accelerator_vendor or self.accelerator_vendor
        models = req.accelerator_models
        if self.accelerator_models:
            if models:
                # Intersect when both workload and placement specify hard models
                allowed = {m.lower() for m in self.accelerator_models}
                merged = tuple(m for m in models if m.lower() in allowed)
                models = merged or self.accelerator_models
            else:
                models = self.accelerator_models
        if vendor == req.accelerator_vendor and models == req.accelerator_models:
            return req
        return replace(req, accelerator_vendor=vendor, accelerator_models=models)

    def tolerates(self, taint: Taint) -> bool:
        return any(tol.tolerates(taint) for tol in self.tolerations)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.pool is not None:
            out["pool"] = self.pool
        if self.fallback_pools:
            out["fallback_pools"] = list(self.fallback_pools)
        if self.region is not None:
            out["region"] = self.region
        if self.workload_kind is not None:
            out["workload_kind"] = self.workload_kind.value
        if self.node_selector:
            out["node_selector"] = dict(self.node_selector)
        if self.accelerator_vendor is not None:
            out["accelerator_vendor"] = self.accelerator_vendor
        if self.accelerator_models:
            out["accelerator_models"] = list(self.accelerator_models)
        if self.tolerations:
            out["tolerations"] = [t.to_dict() for t in self.tolerations]
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> PlacementConstraints:
        if not raw:
            return NO_PLACEMENT
        if not isinstance(raw, dict):
            raise ValueError("placement must be an object")
        selector = raw.get("node_selector") or {}
        if not isinstance(selector, dict):
            raise ValueError("node_selector must be a key/value object")
        raw_tols = raw.get("tolerations") or []
        if not isinstance(raw_tols, list):
            raise ValueError("tolerations must be a list")
        tolerations = tuple(Toleration.from_dict(item) for item in raw_tols)
        raw_models = raw.get("accelerator_models") or ()
        if isinstance(raw_models, str):
            raw_models = (raw_models,)
        # Convenience alias: node_selector["gpu.model"] also enforces accelerator_models if set
        selector_items: list[tuple[str, str]] = []
        extra_models: list[str] = list(raw_models)
        vendor = raw.get("accelerator_vendor")
        for k, v in selector.items():
            key = str(k).strip()
            val = str(v).strip()
            if key == "gpu.model" and val:
                extra_models.append(val)
            elif key == "gpu.vendor" and val and not vendor:
                vendor = val
            else:
                selector_items.append((key, val))
        return cls(
            pool=raw.get("pool"),
            fallback_pools=tuple(raw.get("fallback_pools") or ()),
            region=raw.get("region"),
            workload_kind=raw.get("workload_kind"),
            node_selector=tuple(sorted(selector_items)),
            accelerator_vendor=vendor,
            accelerator_models=tuple(dict.fromkeys(extra_models)),
            tolerations=tolerations,
        )


NO_PLACEMENT = PlacementConstraints()


@dataclass(frozen=True)
class PlacementDecision:
    """Result of evaluating placement for a task group (used by both reconciler & dry-run API, S04)."""

    schedulable: bool
    chosen_server_ids: tuple[int, ...] = ()
    chosen_site: str | None = None
    matched_pool: str | None = None
    used_fallback: bool = False
    pending_reason: PendingReason | None = None
    detail: str | None = None
    unmet_requirements: dict[str, int] = field(default_factory=dict)
    evaluated_nodes: int = 0
    eligible_nodes: int = 0
    quota_blocked: bool = False
    credits_blocked: bool = False
    gang_size: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedulable": self.schedulable,
            "chosen_server_ids": list(self.chosen_server_ids),
            "chosen_site": self.chosen_site,
            "matched_pool": self.matched_pool,
            "used_fallback": self.used_fallback,
            "pending_reason": self.pending_reason.value if self.pending_reason else None,
            "detail": self.detail,
            "unmet_requirements": dict(sorted(self.unmet_requirements.items())),
            "evaluated_nodes": self.evaluated_nodes,
            "eligible_nodes": self.eligible_nodes,
            "quota_blocked": self.quota_blocked,
            "credits_blocked": self.credits_blocked,
            "gang_size": self.gang_size,
        }
