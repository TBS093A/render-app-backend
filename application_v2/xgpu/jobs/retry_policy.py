"""Typed Failure Reasons, Per-Reason Retry Policies (T05) & Job Time Budgets / Pause-Resume (T06).

Design invariants:
- T05: Every attempt failure is classified into a typed ``FailureReason`` (``USER_ERROR``,
  ``VALIDATION_ERROR``, ``OOM``, ``HARDWARE``, ``TRANSFER``, ``PREEMPTION``, ``NCCL``).
  - User/validation errors are NEVER retried (budget = 0).
  - Preemption NEVER consumes failure retry budget.
  - Transient errors use bounded exponential backoff with deterministic jitter.
  - OOM can trigger an optional resource fallback plan (e.g. stepping up required VRAM).
- T06: ``JobTimeBudget`` enforces ``max_run_duration_seconds``, ``max_queue_wait_seconds``,
  absolute ``deadline_at``, and ``gang_warmup_timeout_seconds`` — persisted as pure data so
  deadlines survive control-plane restarts. Distinguishes ``CANCEL``, ``PAUSE``, and ``RESUME``.
"""

from __future__ import annotations

import enum
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any


class FailureReason(str, enum.Enum):
    USER_ERROR = "USER_ERROR"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    OOM = "OOM"
    HARDWARE = "HARDWARE"
    TRANSFER = "TRANSFER"
    PREEMPTION = "PREEMPTION"
    NCCL = "NCCL"
    TIMEOUT = "TIMEOUT"


@dataclass(frozen=True)
class RetryPolicy:
    max_retries_by_reason: dict[FailureReason, int]
    base_backoff_seconds: float = 5.0
    max_backoff_seconds: float = 300.0
    oom_vram_fallback_multiplier: float = 1.5

    @classmethod
    def default(cls) -> RetryPolicy:
        return cls(
            max_retries_by_reason={
                FailureReason.USER_ERROR: 0,
                FailureReason.VALIDATION_ERROR: 0,
                FailureReason.OOM: 1,
                FailureReason.HARDWARE: 3,
                FailureReason.TRANSFER: 3,
                FailureReason.NCCL: 2,
                FailureReason.TIMEOUT: 0,
                FailureReason.PREEMPTION: 999_999,  # preemption does not burn retry budget
            }
        )


@dataclass(frozen=True)
class RetryDecision:
    should_retry: bool
    reason: FailureReason
    consumes_budget: bool
    backoff_seconds: float
    fallback_min_vram_mb: int | None = None
    explanation: str = ""


def classify_failure(error: str | None, attempt_status: str = "FAILED") -> FailureReason:
    """Classify an attempt failure message & status into a typed ``FailureReason`` (T05)."""
    status_upper = (attempt_status or "").upper()
    if status_upper == "LOST":
        return FailureReason.HARDWARE
    if status_upper == "PREEMPTED":
        return FailureReason.PREEMPTION
    msg = (error or "").lower()
    if not msg:
        return FailureReason.HARDWARE
    if any(k in msg for k in ("out of memory", "cuda oom", "outofmemoryerror", "cublas_status_alloc_failed", "oomkilled")):
        return FailureReason.OOM
    if any(k in msg for k in ("nccl", "allreduce", "rendezvous", "gloo")):
        return FailureReason.NCCL
    if any(k in msg for k in ("download failed", "upload failed", "presign", "s3 ", "minio", "connection reset", "broken pipe")):
        return FailureReason.TRANSFER
    if any(k in msg for k in ("xid", "ecc", "gpu fell off", "nvml", "hardware fault", "lease expired")):
        return FailureReason.HARDWARE
    if any(
        k in msg
        for k in (
            "validationerror",
            "invalid params",
            "invalid config",
            "invalid configuration",
            "schema validation",
            "admission denied",  # SEC08: retrying the same unadmitted image never helps
        )
    ):
        return FailureReason.VALIDATION_ERROR
    if any(
        k in msg
        for k in (
            "syntaxerror",
            "importerror",
            "modulenotfounderror",
            "filenotfounderror",
            "keyerror",
            "typeerror",
            "valueerror",
            "user error",
            "config error",
            "unrecognized arguments",
            "no such file or directory",
        )
    ):
        return FailureReason.USER_ERROR
    return FailureReason.HARDWARE


def evaluate_retry(
    *,
    reason: FailureReason,
    prior_reason_failures: int,
    policy: RetryPolicy | None = None,
    current_vram_mb: int | None = None,
    seed_key: str = "job",
) -> RetryDecision:
    """Decide whether to retry an attempt based on typed FailureReason & separate budgets (T05)."""
    pol = policy or RetryPolicy.default()
    if reason == FailureReason.PREEMPTION:
        return RetryDecision(
            should_retry=True,
            reason=reason,
            consumes_budget=False,
            backoff_seconds=0.0,
            explanation="Preemption never consumes failure retry budget",
        )

    limit = pol.max_retries_by_reason.get(reason, 0)
    if limit <= 0 or prior_reason_failures >= limit:
        return RetryDecision(
            should_retry=False,
            reason=reason,
            consumes_budget=True,
            backoff_seconds=0.0,
            explanation=f"{reason.value} retry budget exhausted ({prior_reason_failures}/{limit})",
        )

    # Deterministic jitter in [0.85, 1.15] so retries never thundering-herd and tests are reproducible
    raw_backoff = min(pol.max_backoff_seconds, pol.base_backoff_seconds * (2**prior_reason_failures))
    digest = hashlib.sha256(f"{seed_key}:{reason.value}:{prior_reason_failures}".encode()).digest()
    jitter = 0.85 + (digest[0] / 255.0) * 0.30
    backoff = round(raw_backoff * jitter, 3)

    fallback_vram: int | None = None
    if reason == FailureReason.OOM and current_vram_mb:
        fallback_vram = int(current_vram_mb * pol.oom_vram_fallback_multiplier)

    return RetryDecision(
        should_retry=True,
        reason=reason,
        consumes_budget=True,
        backoff_seconds=backoff,
        fallback_min_vram_mb=fallback_vram,
        explanation=f"Retrying {reason.value} ({prior_reason_failures + 1}/{limit}) after {backoff}s",
    )


# ---------------------------------------------------------------------------
# T06 — Persistent Time Budgets, Deadlines & User Pause / Resume / Cancel
# ---------------------------------------------------------------------------


class JobControlState(str, enum.Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"
    SUCCEEDED = "SUCCEEDED"


@dataclass
class JobTimeBudget:
    """Serializable job time budget surviving control-plane restarts (T06)."""

    job_id: str
    created_at: datetime
    state: JobControlState = JobControlState.PENDING
    started_at: datetime | None = None
    gang_ready_at: datetime | None = None
    max_queue_wait_seconds: int | None = None
    max_run_duration_seconds: int | None = None
    gang_warmup_timeout_seconds: int | None = None
    deadline_at: datetime | None = None
    accumulated_run_seconds: float = 0.0
    last_checkpoint_id: str | None = None
    timeout_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "created_at": self.created_at.isoformat(),
            "state": self.state.value,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "gang_ready_at": self.gang_ready_at.isoformat() if self.gang_ready_at else None,
            "max_queue_wait_seconds": self.max_queue_wait_seconds,
            "max_run_duration_seconds": self.max_run_duration_seconds,
            "gang_warmup_timeout_seconds": self.gang_warmup_timeout_seconds,
            "deadline_at": self.deadline_at.isoformat() if self.deadline_at else None,
            "accumulated_run_seconds": self.accumulated_run_seconds,
            "last_checkpoint_id": self.last_checkpoint_id,
            "timeout_reason": self.timeout_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobTimeBudget:
        return cls(
            job_id=data["job_id"],
            created_at=datetime.fromisoformat(data["created_at"]),
            state=JobControlState(data["state"]),
            started_at=datetime.fromisoformat(data["started_at"]) if data.get("started_at") else None,
            gang_ready_at=datetime.fromisoformat(data["gang_ready_at"]) if data.get("gang_ready_at") else None,
            max_queue_wait_seconds=data.get("max_queue_wait_seconds"),
            max_run_duration_seconds=data.get("max_run_duration_seconds"),
            gang_warmup_timeout_seconds=data.get("gang_warmup_timeout_seconds"),
            deadline_at=datetime.fromisoformat(data["deadline_at"]) if data.get("deadline_at") else None,
            accumulated_run_seconds=float(data.get("accumulated_run_seconds", 0.0)),
            last_checkpoint_id=data.get("last_checkpoint_id"),
            timeout_reason=data.get("timeout_reason"),
        )

    def pause(self, *, now: datetime, checkpoint_id: str | None = None) -> None:
        if self.state not in (JobControlState.PENDING, JobControlState.RUNNING):
            raise ValueError(f"Cannot pause job in state {self.state.value}")
        if self.state == JobControlState.RUNNING and self.started_at is not None:
            self.accumulated_run_seconds += max(0.0, (now - self.started_at).total_seconds())
            self.started_at = None
        if checkpoint_id:
            self.last_checkpoint_id = checkpoint_id
        self.state = JobControlState.PAUSED

    def resume(self, *, now: datetime) -> None:
        if self.state != JobControlState.PAUSED:
            raise ValueError(f"Cannot resume job in state {self.state.value}; must be PAUSED")
        if self.deadline_at is not None and now >= self.deadline_at:
            self.state = JobControlState.TIMED_OUT
            self.timeout_reason = "deadline_exceeded"
            raise TimeoutError("Cannot resume job: absolute deadline already passed")
        self.state = JobControlState.PENDING

    def cancel(self) -> None:
        if self.state in (JobControlState.SUCCEEDED, JobControlState.TIMED_OUT):
            return
        self.state = JobControlState.CANCELLED

    def evaluate_timeouts(self, now: datetime) -> str | None:
        """Check absolute deadline, queue wait, gang warmup, and run duration; returns reason if timed out."""
        if self.state in (JobControlState.CANCELLED, JobControlState.TIMED_OUT, JobControlState.SUCCEEDED):
            return self.timeout_reason
        if self.deadline_at is not None and now >= self.deadline_at:
            self.state = JobControlState.TIMED_OUT
            self.timeout_reason = "deadline_exceeded"
            return self.timeout_reason
        if self.state == JobControlState.PENDING and self.max_queue_wait_seconds is not None:
            if (now - self.created_at) >= timedelta(seconds=self.max_queue_wait_seconds):
                self.state = JobControlState.TIMED_OUT
                self.timeout_reason = "max_queue_wait_exceeded"
                return self.timeout_reason
        if self.state == JobControlState.RUNNING and self.started_at is not None:
            if (
                self.gang_warmup_timeout_seconds is not None
                and self.gang_ready_at is None
                and (now - self.started_at) >= timedelta(seconds=self.gang_warmup_timeout_seconds)
            ):
                self.state = JobControlState.TIMED_OUT
                self.timeout_reason = "gang_warmup_timeout"
                return self.timeout_reason
            elapsed = self.accumulated_run_seconds + max(0.0, (now - self.started_at).total_seconds())
            if self.max_run_duration_seconds is not None and elapsed >= self.max_run_duration_seconds:
                self.state = JobControlState.TIMED_OUT
                self.timeout_reason = "max_run_duration_exceeded"
                return self.timeout_reason
        return None
