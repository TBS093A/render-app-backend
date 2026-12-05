from types import SimpleNamespace

import pytest

from xgpu.jobs.domain import AttemptStatus, InvalidTransition, JobStatus, TaskStatus, can_transition, transition


def test_allowed_transitions_change_status():
    task = SimpleNamespace(status=TaskStatus.PENDING)
    assert transition(task, TaskStatus.ASSIGNED) is True
    assert transition(task, TaskStatus.RUNNING) is True
    assert transition(task, TaskStatus.SUCCEEDED) is True
    assert task.status == TaskStatus.SUCCEEDED


def test_same_status_is_a_noop():
    job = SimpleNamespace(status=JobStatus.RUNNING)
    assert transition(job, JobStatus.RUNNING) is False


@pytest.mark.parametrize(
    "current,target",
    [
        (JobStatus.SUCCEEDED, JobStatus.RUNNING),
        (JobStatus.CANCELLED, JobStatus.PENDING),
        (TaskStatus.SUCCEEDED, TaskStatus.RUNNING),
        (TaskStatus.CANCELLED, TaskStatus.PENDING),
        (TaskStatus.PENDING, TaskStatus.RUNNING),
        (AttemptStatus.REJECTED, AttemptStatus.SUCCEEDED),
        (AttemptStatus.FAILED, AttemptStatus.REJECTED),
        (AttemptStatus.LOST, AttemptStatus.RUNNING),
        (AttemptStatus.SUCCEEDED, AttemptStatus.FAILED),
    ],
)
def test_forbidden_transitions_raise(current, target):
    entity = SimpleNamespace(status=current)
    with pytest.raises(InvalidTransition):
        transition(entity, target)
    assert entity.status == current


def test_retry_path_is_allowed():
    assert can_transition(TaskStatus.RUNNING, TaskStatus.PENDING)
    assert can_transition(TaskStatus.ASSIGNED, TaskStatus.PENDING)


def test_a_rejected_result_sends_the_task_back():
    assert can_transition(AttemptStatus.SUCCEEDED, AttemptStatus.REJECTED)
    assert can_transition(TaskStatus.SUCCEEDED, TaskStatus.PENDING)
    assert can_transition(TaskStatus.SUCCEEDED, TaskStatus.FAILED)


def test_status_stored_as_string_is_coerced():
    attempt = SimpleNamespace(status="ASSIGNED")
    assert transition(attempt, AttemptStatus.RUNNING) is True
