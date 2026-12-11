import uuid
from datetime import datetime

from sqlalchemy import JSON, Column, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from xgpu.db import Base
from xgpu.jobs.domain import JobStatus


class Pipeline(Base):
    """Steps run in order, one job per step; a step starts when the one before it succeeded.

    ``steps`` is what the user asked for: [{"workload_type", "params"}]; the params a step takes
    from the previous job's result (Workload.chains_from) are filled in when its job is submitted.
    The status follows the job lifecycle (same states and transitions).
    """

    __tablename__ = "pipelines"
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(200), nullable=True)
    steps = Column(JSON, nullable=False)
    mode = Column(String(16), nullable=False, default="linear")
    dag_state = Column(JSON, nullable=True)
    current_step = Column(Integer, nullable=False, default=0)
    status = Column(
        Enum(JobStatus, name="job_status", create_type=False), nullable=False, default=JobStatus.PENDING, index=True
    )
    priority = Column(Integer, nullable=False, default=0)
    error = Column(Text, nullable=True)
    result = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)
    idempotency_key = Column(String(128), nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_pipelines_user_idempotency_key"),)

    jobs = relationship("Job", back_populates="pipeline", order_by="Job.pipeline_step")

    def job_of(self, step: int):
        return next((job for job in self.jobs if job.pipeline_step == step), None)
