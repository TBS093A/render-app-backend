"""Workload plugins (strategy pattern + registry).

A workload type knows how to validate its parameters, split a job into task groups, describe
what a node must provide, build the concrete command for an attempt and finish the job. The
scheduler and the agent protocol are generic and never look inside the parameters.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from xgpu.identity.models import User
    from xgpu.jobs.models import Attempt, Job, Task
    from xgpu.storage.base import Storage


class WorkloadError(Exception):
    """Invalid job request; ``status_code`` is used by the API."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class Requirements:
    gpu: bool = True
    min_gpu_memory_mb: int = 0


@dataclass(frozen=True)
class TaskSpec:
    spec: dict[str, Any]


@dataclass(frozen=True)
class GroupSpec:
    """Tasks that start together; ``len(tasks) > 1`` means gang scheduling on one site."""

    tasks: list[TaskSpec]


@dataclass
class Assignment:
    """What an agent needs to run one attempt (serialised into the heartbeat response)."""

    image: str
    command: list[str]
    env: dict[str, str] = field(default_factory=dict)
    inputs: list[dict[str, str]] = field(default_factory=list)  # [{"url": ..., "path": ...}]
    outputs: dict[str, Any] = field(default_factory=dict)  # {"local_dir", "prefix", "upload": {...}}
    progress: dict[str, Any] | None = None  # how the agent turns log lines into 0..1


@dataclass
class AssignmentContext:
    job: Job
    task: Task
    attempt: Attempt
    peers: list[Attempt]  # attempts of the same gang (including this one), ordered by rank
    storage: Storage


class Workload(ABC):
    name: ClassVar[str]
    params_model: ClassVar[type[BaseModel]]
    description: ClassVar[str] = ""

    def validate(self, db: Session, user: User, raw_params: dict) -> BaseModel:
        """Parse and authorise the parameters; raise WorkloadError when they are not acceptable."""
        try:
            return self.params_model.model_validate(raw_params)
        except Exception as exc:  # pydantic.ValidationError
            raise WorkloadError(str(exc)) from exc

    def resolve(self, db: Session, params: BaseModel) -> dict:
        """Extra values stored with the job at submission (e.g. storage keys of inputs).

        Keys should start with ``_`` so they never collide with user parameters.
        """
        return {}

    def parse(self, params: dict) -> BaseModel:
        return self.params_model.model_validate(params)

    @abstractmethod
    def requirements(self, params: BaseModel) -> Requirements: ...

    @abstractmethod
    def plan(self, params: BaseModel) -> list[GroupSpec]: ...

    @abstractmethod
    def build_assignment(self, ctx: AssignmentContext) -> Assignment: ...

    def finalize(self, db: Session, job: Job) -> dict | None:
        """Called once when every task succeeded; returns the job result."""
        return None


_REGISTRY: dict[str, Workload] = {}


def register(workload: Workload) -> Workload:
    _REGISTRY[workload.name] = workload
    return workload


def unregister(name: str) -> None:
    _REGISTRY.pop(name, None)


def get_workload(name: str) -> Workload:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise WorkloadError(f"Unknown workload type: {name}", status_code=400) from None


def all_workloads() -> list[Workload]:
    return list(_REGISTRY.values())
