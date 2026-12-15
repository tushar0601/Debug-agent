"""Worker progress writes and job-scoped timeline queries."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from shared.models import AgentStep
from shared.repositories.job_repository import JobRepository


class AgentStepRepository:
    def __init__(self, session: Session):
        self.session = session

    def append_if_owned(self, step: AgentStep, worker_id: str) -> bool:
        """Hold the parent lock through the insert. The caller owns the commit."""
        if not JobRepository(self.session).lock_owned_running(step.job_id, worker_id):
            return False
        self.session.add(step)
        self.session.flush()
        return True

    @staticmethod
    def _timeline(job_id: UUID):
        # Never fetch tool payloads for public progress polling.
        return select(AgentStep).where(AgentStep.job_id == job_id).options(
            defer(AgentStep.tool_input, raiseload=True),
            defer(AgentStep.tool_output, raiseload=True),
        )

    def list_after(self, job_id: UUID, after_step_index: int) -> list[AgentStep]:
        query = (self._timeline(job_id)
                 .where(AgentStep.step_number > after_step_index)
                 .order_by(AgentStep.step_number))
        return list(self.session.scalars(query))

    def get_by_id(self, job_id: UUID, step_id: UUID) -> AgentStep | None:
        return self.session.scalar(self._timeline(job_id).where(AgentStep.id == step_id))
