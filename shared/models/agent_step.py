"""Observable tool execution records, including unfinished attempts."""

from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import CheckConstraint, Enum, ForeignKey, Integer, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.enums import AgentStepStatus
from shared.models.base import Base, CreatedAtMixin, IdentityMixin

if TYPE_CHECKING:
    from shared.models.debug_job import DebugJob


class AgentStep(IdentityMixin, CreatedAtMixin, Base):
    __tablename__ = "agent_steps"
    __table_args__ = (
        UniqueConstraint("job_id", "step_number", name="uq_agent_steps_job_id_step_number"),
        CheckConstraint("step_number >= 1", name="step_number_positive"),
        CheckConstraint("duration_ms >= 0", name="duration_ms_nonnegative"),
    )

    job_id: Mapped[UUID] = mapped_column(ForeignKey("debug_jobs.id", ondelete="RESTRICT"))
    step_number: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String)
    tool_input: Mapped[Any] = mapped_column(JSONB(none_as_null=True), nullable=False)
    tool_output: Mapped[Any | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    status: Mapped[AgentStepStatus] = mapped_column(
        Enum(AgentStepStatus, name="agent_step_status", validate_strings=True),
        server_default=text("'RUNNING'"),
    )
    duration_ms: Mapped[int | None] = mapped_column(Integer)

    job: Mapped["DebugJob"] = relationship(back_populates="steps")
