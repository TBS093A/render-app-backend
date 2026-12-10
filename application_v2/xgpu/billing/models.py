import enum
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
)

from xgpu.db import Base


class EntryKind(str, enum.Enum):
    GRANT = "GRANT"  # credits given by an admin (or at sign-up)
    USAGE = "USAGE"  # a job ran on another user's node: negative
    EARNING = "EARNING"  # another user's job ran on this user's node: positive
    ADJUSTMENT = "ADJUSTMENT"  # corrections by an admin, either sign


class CreditEntry(Base):
    """One line of a user's credit ledger; the balance is the sum of the user's lines.

    Lines are only added, never changed: usage is metered per attempt in slices (``seconds`` of
    ``attempt_id`` on its node), so a long-running attempt (an endpoint replica) is billed while
    it runs, not only at its end.
    """

    __tablename__ = "credit_entries"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(Enum(EntryKind, name="credit_entry_kind"), nullable=False)
    amount = Column(Numeric(14, 4), nullable=False)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    attempt_id = Column(Integer, ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True)
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="SET NULL"), nullable=True)
    seconds = Column(Float, nullable=True)
    note = Column(String(500), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)


class RateCard(Base):
    """Versioned pricing schedule per GPU SKU, ComputePool and/or provider (B01).

    Separates ``user_*_hour`` (billed to the job owner) from ``provider_*_hour`` (cost/payout
    to the compute provider) so margin & provider reconciliation stay explicit.
    """

    __tablename__ = "rate_cards"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)
    pool_id = Column(Integer, ForeignKey("compute_pools.id", ondelete="SET NULL"), nullable=True, index=True)
    provider_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    gpu_sku = Column(String(128), nullable=True, index=True)
    user_gpu_hour = Column(Numeric(14, 4), nullable=False)
    user_cpu_hour = Column(Numeric(14, 4), nullable=False, default=0)
    provider_gpu_hour = Column(Numeric(14, 4), nullable=False)
    provider_cpu_hour = Column(Numeric(14, 4), nullable=False, default=0)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    effective_from = Column(DateTime, nullable=False, default=datetime.utcnow)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("name", "version", name="uq_rate_cards_name_version"),)


class PriceSnapshot(Base):
    """Immutable price version captured for one Attempt at metering start (B01).

    Ensures later RateCard version updates never retroactively alter in-flight attempt charges.
    """

    __tablename__ = "price_snapshots"
    id = Column(Integer, primary_key=True)
    attempt_id = Column(Integer, ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    rate_card_id = Column(Integer, ForeignKey("rate_cards.id", ondelete="SET NULL"), nullable=True)
    rate_card_version = Column(Integer, nullable=False, default=0)
    gpu_sku = Column(String(128), nullable=True)
    pool_id = Column(Integer, nullable=True)
    user_gpu_hour = Column(Numeric(14, 4), nullable=False)
    user_cpu_hour = Column(Numeric(14, 4), nullable=False)
    provider_gpu_hour = Column(Numeric(14, 4), nullable=False)
    provider_cpu_hour = Column(Numeric(14, 4), nullable=False)
    captured_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AllocationUsage(Base):
    """Idempotent per-slice billing record based on actually allocated devices (B01).

    Distinguishes ``user_charge``, ``provider_cost`` and ``platform_margin``; unique on
    ``(attempt_id, period_start, period_end)`` so replayed reconciler passes never double-bill.
    """

    __tablename__ = "allocation_usage"
    id = Column(Integer, primary_key=True)
    attempt_id = Column(Integer, ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="SET NULL"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    price_snapshot_id = Column(Integer, ForeignKey("price_snapshots.id", ondelete="SET NULL"), nullable=True)
    period_start = Column(DateTime, nullable=False)
    period_end = Column(DateTime, nullable=False)
    seconds = Column(Float, nullable=False)
    allocated_gpus = Column(Integer, nullable=False, default=0)
    allocated_cpu_cores = Column(Float, nullable=False, default=0.0)
    allocated_ram_mb = Column(Integer, nullable=False, default=0)
    user_charge = Column(Numeric(14, 4), nullable=False)
    provider_cost = Column(Numeric(14, 4), nullable=False)
    platform_margin = Column(Numeric(14, 4), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)

    __table_args__ = (
        UniqueConstraint("attempt_id", "period_start", "period_end", name="uq_allocation_usage_slice"),
    )


class BudgetExceededPolicy(str, enum.Enum):
    NOTIFY_ONLY = "NOTIFY_ONLY"
    BLOCK_NEW_JOBS = "BLOCK_NEW_JOBS"
    CHECKPOINT_AND_STOP = "CHECKPOINT_AND_STOP"


class ProjectBudget(Base):
    """Per-project FinOps budget with soft/hard limits, reservations, and exceeded policy (B02)."""

    __tablename__ = "project_budgets"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True, index=True)
    soft_limit = Column(Numeric(14, 4), nullable=False)
    hard_limit = Column(Numeric(14, 4), nullable=True)
    alert_thresholds_pct = Column(JSON, nullable=False, default=lambda: [50, 80, 100])
    exceeded_policy = Column(
        Enum(BudgetExceededPolicy, name="budget_exceeded_policy"),
        nullable=False,
        default=BudgetExceededPolicy.BLOCK_NEW_JOBS,
    )
    reserved_amount = Column(Numeric(14, 4), nullable=False, default=0)
    period_start = Column(DateTime, nullable=False, default=datetime.utcnow)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class BudgetAlert(Base):
    """Deduplicated threshold alert record per (budget_id, period_start, threshold_pct) (B02)."""

    __tablename__ = "budget_alerts"
    id = Column(Integer, primary_key=True)
    budget_id = Column(Integer, ForeignKey("project_budgets.id", ondelete="CASCADE"), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    period_start = Column(DateTime, nullable=False)
    threshold_pct = Column(Integer, nullable=False)
    spent_amount = Column(Numeric(14, 4), nullable=False)
    limit_amount = Column(Numeric(14, 4), nullable=False)
    fired_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("budget_id", "period_start", "threshold_pct", name="uq_budget_alert_dedup"),
    )
