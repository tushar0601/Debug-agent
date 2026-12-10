"""Durable job metadata, execution ownership, and final results."""

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.enums import JobStatus
from shared.models.base import Base, CreatedAtMixin, IdentityMixin, UpdatedAtMixin

if TYPE_CHECKING:
    from shared.models.agent_step import AgentStep
    from shared.models.user import User


class DebugJob(IdentityMixin, CreatedAtMixin, UpdatedAtMixin, Base):
    __tablename__ = "debug_jobs"
    __table_args__ = (
        CheckConstraint("input_tokens >= 0", name="input_tokens_nonnegative"),
        CheckConstraint("output_tokens >= 0", name="output_tokens_nonnegative"),
        Index("ix_debug_jobs_status_created_at", "status", "created_at"),
        Index("ix_debug_jobs_user_id_created_at", "user_id", "created_at"),
        Index("uq_debug_jobs_active_user", "user_id", unique=True,
              postgresql_where=text("status IN ('PENDING', 'RUNNING')")),
    )

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    repository_url: Mapped[str] = mapped_column(Text)
    branch: Mapped[str] = mapped_column(String)
    commit_sha: Mapped[str | None] = mapped_column(String)
    issue_description: Mapped[str] = mapped_column(Text)
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status", validate_strings=True), server_default=text("'PENDING'")
    )
    final_patch: Mapped[str | None] = mapped_column(Text)
    final_summary: Mapped[str | None] = mapped_column(Text)
    test_results: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    output_tokens: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    worker_id: Mapped[str | None] = mapped_column(String)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    container_id: Mapped[str | None] = mapped_column(String)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped["User"] = relationship(back_populates="jobs")
    steps: Mapped[list["AgentStep"]] = relationship(
        back_populates="job", passive_deletes="all", order_by="AgentStep.step_number"
    )
