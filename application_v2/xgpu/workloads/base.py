"""Workload plugins (strategy pattern + registry).

A workload type knows how to validate its parameters, split a job into task groups, describe
what a node must provide, build the concrete command for an attempt and finish the job. The
scheduler and the agent protocol are generic and never look inside the parameters.
"""

from __future__ import annotations

import random
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel

from xgpu.scheduling.resources import ResourceRequest

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from xgpu.identity.models import User
    from xgpu.jobs.models import Attempt, Job, Task
    from xgpu.storage.base import Storage


# Container paths every workload uses: inputs are downloaded under WORK_IN, everything the
# command writes to WORK_OUT is uploaded to the assignment's output prefix.
WORK_ROOT = "/work"  # the attempt folder as the container sees it (the agent's ContainerWorkRoot)
WORK_IN = "/work/in"
WORK_OUT = "/work/out"


class WorkloadError(Exception):
    """Invalid job request; ``status_code`` is used by the API."""

    def __init__(self, message: str, status_code: int = 422):
        super().__init__(message)
        self.status_code = status_code


Requirements = ResourceRequest


@dataclass(frozen=True)
class TaskSpec:
    spec: dict[str, Any]
    max_attempts: int = 3  # attempts before the task fails (1: never retried, e.g. single-use secrets)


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
    # None: the sandbox without network. {"mode": "site", "ports": [...]}: the host network, so the
    # ranks of a gang reach each other (and the master listens on the ports) over the site overlay.
    # {"mode": "internet"}: outbound internet, writable root, the image's own user (ci-runner).
    # {"requests": dir, "responses": dir}: a long-running server (inference endpoint replica). The agent
    # writes each claimed request as <id>.json into requests and sends back the <id>.json files the
    # container writes into responses.
    relay: dict[str, str] | None = None
    network: dict[str, Any] | None = None
    # A native node (no Docker): the Python environment the image would have brought,
    # {"version", "torch", "packages"} (xgpu.workloads.python_runtime). Docker agents ignore it.
    python: dict[str, Any] | None = None


def upload_outputs(storage: Storage, prefix: str, local_dir: str = WORK_OUT) -> dict[str, Any]:
    """``Assignment.outputs``: upload every file the command wrote to ``local_dir`` under ``prefix``."""
    return {"local_dir": local_dir, "prefix": prefix, "upload": storage.presign_post(prefix)}


def check_prefix(job: Job, task: Task) -> str:
    """Output prefix of a check task: apart from the job's results, removed after the verdict."""
    return f"{job.user_id}/checks/{job.id}/{task.id}/"


def permille_progress() -> dict[str, Any]:
    """``Assignment.progress`` for scripts that print ``Progress:<0..1000>`` (training steps)."""
    return frame_progress(r"Progress:(\d+)", 0, 1000)


def frame_progress(pattern: str, frame_start: int, frame_end: int) -> dict[str, Any]:
    """``Assignment.progress``: the first group of ``pattern`` is the frame being worked on."""
    return {"pattern": pattern, "kind": "frame", "frame_start": frame_start, "frame_end": frame_end}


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
    # Pipelines: which workloads this one can follow, and which of its params come from the
    # previous job's result: {previous workload: {param: result key}}.
    chains_from: ClassVar[dict[str, dict[str, str]]] = {}
    # Started by the platform itself (e.g. endpoint replicas), never submitted by users as jobs.
    internal: ClassVar[bool] = False
    # Grace window (seconds) granted on preemption/drain to flush a durable checkpoint (T04).
    checkpoint_grace_seconds: ClassVar[int] = 0
    # The user picks the image (not the operator): SEC08 then needs a project admission decision.
    user_supplied_image: ClassVar[bool] = False

    def bind(self, previous: Job) -> dict:
        """Params taken from the result of ``previous`` (the step before this one in a pipeline)."""
        binding = self.chains_from.get(previous.workload_type)
        if binding is None:
            raise WorkloadError(f"{self.name} cannot follow {previous.workload_type}")
        result = previous.result or {}
        return {param: result.get(key) for param, key in binding.items()}

    def validate(self, db: Session, user: User, raw_params: dict) -> BaseModel:
        """Parse and authorise the parameters; raise WorkloadError when they are not acceptable."""
        try:
            return self.params_model.model_validate(raw_params)
        except Exception as exc:  # pydantic.ValidationError
            raise WorkloadError(str(exc)) from exc

    def resolve(self, db: Session, params: BaseModel, storage: Storage) -> dict:
        """Extra values stored with the job at submission (e.g. storage keys of inputs), so every
        attempt sees the same inputs. May raise WorkloadError (e.g. nothing to process).

        Keys start with ``_``: they never collide with user parameters and the API hides them.
        """
        return {}

    def parse(self, params: dict) -> BaseModel:
        return self.params_model.model_validate(params)

    @abstractmethod
    def requirements(self, params: BaseModel) -> Requirements: ...

    @abstractmethod
    def plan(self, params: BaseModel, resolved: dict | None = None) -> list[GroupSpec]:
        """Task groups of the job; ``resolved`` is what ``resolve`` returned (e.g. the frozen input
        keys, when the number of tasks depends on them)."""

    @abstractmethod
    def build_assignment(self, ctx: AssignmentContext) -> Assignment: ...

    def finalize(self, db: Session, storage: Storage, job: Job) -> dict | None:
        """Called once when every task succeeded; returns the job result."""
        return None

    def output_prefix(self, job: Job) -> str | None:
        """Storage prefix of the job's results (listed by GET /jobs/{id}/outputs); None: no files."""
        return None

    # --- result verification (xgpu.verification) ------------------------------------------------

    def check_spec(self, params: BaseModel, spec: dict, rng: random.Random) -> dict | None:
        """Spec of a check task: a small sample of the task with ``spec`` that another node re-does
        and that can be compared with the original output. None: this workload is not checked."""
        return None

    def compare(self, storage: Storage, job: Job, task: Task, check: Task) -> str | None:
        """After ``check`` succeeded: None when its output agrees with ``task``'s, otherwise what
        differs. Raises when the comparison cannot be made (the verdict is inconclusive)."""
        raise NotImplementedError(f"{self.name} has no comparison")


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
