"""Preemption: guests make room for more urgent work.

A guest attempt (work of a user on someone else's node) may be stopped when a group that cannot
start otherwise:
- belongs to the node's owner (owners always get their hardware back), or
- has a strictly higher priority than the guest's job.

Work on one's own node is never preempted, and the strict ordering means a preempted guest can
never preempt its way back. The stopped task returns to the queue without using up a try
(``jobs.service.preempt_attempt``); workloads that keep checkpoints resume from them.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime

from sqlalchemy.orm import Session

from xgpu.compute.models import Server
from xgpu.jobs import service
from xgpu.jobs.domain import ATTEMPT_ACTIVE, AttemptStatus
from xgpu.jobs.models import Attempt, Job, Task, TaskGroup
from xgpu.scheduling.placement import Candidate
from xgpu.scheduling.resources import ResourceRequest
from xgpu.workloads.base import get_workload


@dataclass(frozen=True)
class PreemptionOutcome:
    preempted_now: int = 0
    checkpoint_requested: int = 0
    waiting_for_checkpoint: bool = False


@dataclass
class Victim:
    attempt: Attempt
    priority: int
    gang: bool
    started_at: datetime
    cpu_cores: float = 0.0
    ram_mb: int = 0
    gpu_uuids: tuple[str, ...] = ()
    checkpoint_grace_seconds: int = 0

    @property
    def checkpoint_cost(self) -> float:
        """Estimated disruption/flush cost when evicting this victim (T04).

        Stateless workloads (grace=0) have 0 cost and are preferred victims over stateful
        checkpointing training runs of equal priority.
        """
        if self.checkpoint_grace_seconds <= 0:
            return 0.0
        return float(self.checkpoint_grace_seconds) + 10.0 * max(1, len(self.gpu_uuids))

    def sort_key(self) -> tuple:
        # cheapest first: lowest priority, not a gang, lowest checkpoint cost, least work lost
        return (self.priority, self.gang, self.checkpoint_cost, -self.started_at.timestamp())


def may_evict(victim: Victim, candidate: Candidate, *, user_id: int, priority: int) -> bool:
    return candidate.owner_id == user_id or priority > victim.priority


class Evictions:
    """The guest attempts running on the candidate servers, by server."""

    def __init__(self, db: Session, server_ids: list[int]):
        self.db = db
        self.by_server: dict[int, list[Victim]] = defaultdict(list)
        if not server_ids:
            return
        rows = (
            db.query(Attempt, Job.priority, TaskGroup.size, Job.workload_type)
            .join(Task, Task.id == Attempt.task_id)
            .join(TaskGroup, TaskGroup.id == Task.group_id)
            .join(Job, Job.id == Task.job_id)
            .join(Server, Server.id == Attempt.server_id)
            .filter(
                Attempt.status.in_(list(ATTEMPT_ACTIVE)),
                Attempt.server_id.in_(server_ids),
                Job.user_id != Server.user_id,
            )
            .order_by(Attempt.id)
            .with_for_update(of=[Attempt, Job], skip_locked=True)  # same lock order as expire_leases
            .all()
        )
        for attempt, priority, size, workload_type in rows:
            started = attempt.started_at or attempt.assigned_at
            grace = 0
            try:
                grace = int(getattr(get_workload(workload_type), "checkpoint_grace_seconds", 0) or 0)
            except Exception:
                grace = 0
            self.by_server[attempt.server_id].append(
                Victim(
                    attempt=attempt,
                    priority=priority or 0,
                    gang=size > 1,
                    started_at=started,
                    cpu_cores=float(attempt.allocated_cpu_cores or 0.0),
                    ram_mb=int(attempt.allocated_ram_mb or 0),
                    gpu_uuids=tuple(attempt.allocated_gpu_uuids or ()),
                    checkpoint_grace_seconds=grace,
                )
            )

    def __bool__(self) -> bool:
        return any(self.by_server.values())

    def _evictable(self, candidate: Candidate, *, user_id: int, priority: int) -> list[Victim]:
        return [
            victim
            for victim in self.by_server[candidate.server_id]
            if may_evict(victim, candidate, user_id=user_id, priority=priority)
        ]

    def with_room(self, candidates: list[Candidate], *, user_id: int, priority: int) -> list[Candidate]:
        """Copies of the candidates as if every guest they may evict had been stopped."""
        out: list[Candidate] = []
        for c in candidates:
            victims = self._evictable(c, user_id=user_id, priority=priority)
            cap = c.capacity
            if cap is not None:
                for v in victims:
                    cap = cap.release(cpu_cores=v.cpu_cores, ram_mb=v.ram_mb, gpu_uuids=v.gpu_uuids)
            out.append(replace(c, free_slots=c.free_slots + len(victims), capacity=cap))
        return out

    def make_room(
        self,
        chosen: list[Candidate],
        *,
        user_id: int,
        priority: int,
        now: datetime,
        reason: str,
        req: ResourceRequest | None = None,
    ) -> PreemptionOutcome:
        """Preempt guests until every chosen server has room, respecting checkpoint grace windows (T04).

        When a victim supports graceful checkpointing and is ``RUNNING``, transitions it to
        ``CHECKPOINT_REQUESTED`` without releasing its ``DeviceLease`` yet and sets
        ``waiting_for_checkpoint=True`` so the new attempt waits until checkpoint completion or
        fence expiry.
        """
        preempted_now = 0
        checkpoint_requested = 0
        waiting = False
        for candidate in chosen:
            victims = sorted(self._evictable(candidate, user_id=user_id, priority=priority), key=Victim.sort_key)
            while victims and (
                candidate.free_slots <= 0
                or (req is not None and candidate.capacity is not None and not candidate.capacity.fits(req))
            ):
                victim = victims.pop(0)
                if victim.attempt.status == AttemptStatus.CHECKPOINT_REQUESTED:
                    waiting = True
                    continue
                if victim.attempt.status not in ATTEMPT_ACTIVE:
                    self.by_server[candidate.server_id].remove(victim)
                    continue
                if victim.checkpoint_grace_seconds > 0 and victim.attempt.status == AttemptStatus.RUNNING:
                    outcome = service.request_graceful_preemption(
                        self.db,
                        victim.attempt,
                        now,
                        reason,
                        grace_seconds=victim.checkpoint_grace_seconds,
                    )
                    if outcome == "checkpoint_requested":
                        checkpoint_requested += 1
                    waiting = True
                    # Do NOT release slots/capacity yet: DeviceLease stays fenced until CHECKPOINT_SAVED or deadline!
                    continue
                self.by_server[candidate.server_id].remove(victim)
                service.preempt_attempt(self.db, victim.attempt, now, reason)
                preempted_now += 1
                candidate.free_slots += 1
                candidate.active -= 1
                if candidate.capacity is not None:
                    candidate.capacity = candidate.capacity.release(
                        cpu_cores=victim.cpu_cores, ram_mb=victim.ram_mb, gpu_uuids=victim.gpu_uuids
                    )
        return PreemptionOutcome(
            preempted_now=preempted_now,
            checkpoint_requested=checkpoint_requested,
            waiting_for_checkpoint=waiting,
        )
