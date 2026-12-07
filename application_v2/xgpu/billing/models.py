import enum
from datetime import datetime

from sqlalchemy import Column, DateTime, Enum, Float, ForeignKey, Integer, Numeric, String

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
