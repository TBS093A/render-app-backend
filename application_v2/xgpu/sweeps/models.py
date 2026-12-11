import uuid
from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from xgpu.db import Base
from xgpu.jobs.domain import JobStatus


class Sweep(Base):
    """One workload run with many parameter sets (trials), each an ordinary job.

    ``trials`` is the expanded list of full params, one per trial (base params + grid point or
    explicit overrides). At most ``max_parallel`` trial jobs are active at once; the reconciler
    submits the next ones as earlier ones finish. ``objective`` ({"metric", "goal"}) picks the best
    trial from the jobs' results. The status follows the job lifecycle (same states).
    """

    __tablename__ = "sweeps"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(200), nullable=True)
    workload_type = Column(String, nullable=False)
    trials = Column(JSON, nullable=False)
    search_config = Column(JSON, nullable=True)
    hpo_state = Column(JSON, nullable=True)
    objective = Column(JSON, nullable=True)
    max_parallel = Column(Integer, nullable=False, default=4)
    submitted = Column(Integer, nullable=False, default=0)  # trials 0..submitted-1 have a job
    status = Column(
        Enum(JobStatus, name="job_status", create_type=False), nullable=False, default=JobStatus.PENDING, index=True
    )
    priority = Column(Integer, nullable=False, default=0)
    error = Column(Text, nullable=True)
    result = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    idempotency_key = Column(String(128), nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_sweeps_user_idempotency_key"),)

    jobs = relationship("Job", back_populates="sweep", order_by="Job.sweep_trial")

    def job_of(self, trial: int):
        return next((job for job in self.jobs if job.sweep_trial == trial), None)
