"""Where the tasks of a group may run, as far as result verification is concerned."""

from __future__ import annotations

from xgpu.jobs.domain import AttemptStatus
from xgpu.jobs.models import Attempt, TaskGroup
from xgpu.scheduling.placement import Constraints

# A node checking another one's work needs at least an even record (unless it is the job owner's).
CHECKER_MIN_REPUTATION = 0.5


def _nodes(attempts: list[Attempt]) -> tuple[set[int], set[int]]:
    servers = {a.server_id for a in attempts if a.server_id is not None}
    owners = {a.server.user_id for a in attempts if a.server is not None}
    return servers, owners


def group_limits(group: TaskGroup, min_reputation: float) -> Constraints:
    """- a check task runs on a node of another owner than the node whose work it checks,
    - a task whose result was rejected does not go back to that node's owner,
    - other users' nodes need ``min_reputation`` (checkers: at least an even record)."""
    avoid: list[Attempt] = []
    floor = min_reputation
    for task in group.tasks:
        avoid += [a for a in task.attempt_list if a.status == AttemptStatus.REJECTED]
        if task.is_check:
            avoid += [a for a in task.verifies.attempt_list if a.status == AttemptStatus.SUCCEEDED]
            floor = max(floor, CHECKER_MIN_REPUTATION)
    servers, owners = _nodes(avoid)
    return Constraints(exclude_servers=frozenset(servers), exclude_owners=frozenset(owners), min_reputation=floor)
