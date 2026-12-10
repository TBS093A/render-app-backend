"""Node lifecycle state machine, separated from connectivity ONLINE/OFFLINE (S05).

Connectivity (``ServerStatus``) reflects whether heartbeats are arriving from the host.
Lifecycle (``NodeLifecycleState``) reflects administrative/health schedulability:

- ``SCHEDULABLE``: eligible for new task placement (when ``ONLINE``).
- ``CORDONED``: blocks new task placement; existing tasks keep running.
- ``DRAINING``: blocks new placement and gracefully checkpoints/evicts active attempts; transitions
  automatically to ``MAINTENANCE`` once zero active attempts remain.
- ``MAINTENANCE``: drained and parked for host/driver/OS maintenance.
- ``QUARANTINED``: isolated due to hardware/health fault; agent heartbeats NEVER clear quarantine
  and ``uncordon`` refuses it — requires an explicit operator ``unquarantine`` action.
"""

from __future__ import annotations

import enum


class NodeLifecycleState(str, enum.Enum):
    SCHEDULABLE = "SCHEDULABLE"
    CORDONED = "CORDONED"
    DRAINING = "DRAINING"
    MAINTENANCE = "MAINTENANCE"
    QUARANTINED = "QUARANTINED"


NODE_LIFECYCLE_TRANSITIONS: dict[NodeLifecycleState, frozenset[NodeLifecycleState]] = {
    NodeLifecycleState.SCHEDULABLE: frozenset(
        {
            NodeLifecycleState.CORDONED,
            NodeLifecycleState.DRAINING,
            NodeLifecycleState.MAINTENANCE,
            NodeLifecycleState.QUARANTINED,
        }
    ),
    NodeLifecycleState.CORDONED: frozenset(
        {
            NodeLifecycleState.SCHEDULABLE,
            NodeLifecycleState.DRAINING,
            NodeLifecycleState.MAINTENANCE,
            NodeLifecycleState.QUARANTINED,
        }
    ),
    NodeLifecycleState.DRAINING: frozenset(
        {
            NodeLifecycleState.MAINTENANCE,
            NodeLifecycleState.CORDONED,
            NodeLifecycleState.SCHEDULABLE,
            NodeLifecycleState.QUARANTINED,
        }
    ),
    NodeLifecycleState.MAINTENANCE: frozenset(
        {
            NodeLifecycleState.SCHEDULABLE,
            NodeLifecycleState.CORDONED,
            NodeLifecycleState.DRAINING,
            NodeLifecycleState.QUARANTINED,
        }
    ),
    # QUARANTINED never transitions directly via normal uncordon; only explicit manual unquarantine
    # may move it out of QUARANTINED.
    NodeLifecycleState.QUARANTINED: frozenset(),
}


class LifecycleTransitionError(Exception):
    def __init__(self, current: NodeLifecycleState, target: NodeLifecycleState, detail: str | None = None):
        self.current = current
        self.target = target
        msg = detail or f"Node lifecycle transition {current.value} -> {target.value} is not allowed"
        super().__init__(msg)


def validate_lifecycle_transition(
    current: NodeLifecycleState,
    target: NodeLifecycleState,
    *,
    allow_unquarantine: bool = False,
) -> bool:
    """Return True if transitioning ``current -> target`` changes state, False if idempotent no-op.

    Raises :class:`LifecycleTransitionError` for forbidden transitions (including any attempt to
    leave ``QUARANTINED`` without ``allow_unquarantine=True``).
    """
    if current == target:
        return False
    if current == NodeLifecycleState.QUARANTINED:
        if not allow_unquarantine:
            raise LifecycleTransitionError(
                current,
                target,
                "Node is QUARANTINED and requires explicit manual unquarantine before changing state",
            )
        if target not in {NodeLifecycleState.CORDONED, NodeLifecycleState.SCHEDULABLE, NodeLifecycleState.MAINTENANCE}:
            raise LifecycleTransitionError(current, target)
        return True
    if target not in NODE_LIFECYCLE_TRANSITIONS[current]:
        raise LifecycleTransitionError(current, target)
    return True
