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
from xgpu.jobs.domain import ATTEMPT_ACTIVE
from xgpu.jobs.models import Attempt, Job, Task, TaskGroup
from xgpu.scheduling.placement import Candidate
from xgpu.scheduling.resources import ResourceRequest


@dataclass
class Victim:
    attempt: Attempt
    priority: int
    gang: bool
    started_at: datetime
    cpu_cores: float = 0.0
    ram_mb: int = 0
    gpu_uuids: tuple[str, ...] = ()

    def sort_key(self) -> tuple:
        # cheapest first: lowest priority, not a gang (stopping one member stops all), least work lost
        return (self.priority, self.gang, -self.started_at.timestamp())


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
            db.query(Attempt, Job.priority, TaskGroup.size)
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
        for attempt, priority, size in rows:
            started = attempt.started_at or attempt.assigned_at
            self.by_server[attempt.server_id].append(
                Victim(
                    attempt=attempt,
                    priority=priority or 0,
                    gang=size > 1,
                    started_at=started,
                    cpu_cores=float(attempt.allocated_cpu_cores or 0.0),
                    ram_mb=int(attempt.allocated_ram_mb or 0),
                    gpu_uuids=tuple(attempt.allocated_gpu_uuids or ()),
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
    ) -> int:
        """Preempt guests until every chosen server (a real candidate) has a free slot and fits ``req``."""
        preempted = 0
        for candidate in chosen:
            victims = sorted(self._evictable(candidate, user_id=user_id, priority=priority), key=Victim.sort_key)
            while victims and (
                candidate.free_slots <= 0
                or (req is not None and candidate.capacity is not None and not candidate.capacity.fits(req))
            ):
                victim = victims.pop(0)
                self.by_server[candidate.server_id].remove(victim)
                if victim.attempt.status in ATTEMPT_ACTIVE:  # a gang peer may already be stopped
                    service.preempt_attempt(self.db, victim.attempt, now, reason)
                    preempted += 1
                candidate.free_slots += 1
                candidate.active -= 1
                if candidate.capacity is not None:
                    candidate.capacity = candidate.capacity.release(
                        cpu_cores=victim.cpu_cores, ram_mb=victim.ram_mb, gpu_uuids=victim.gpu_uuids
                    )
        return preempted
