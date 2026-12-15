"""Public progress fields shared by timeline and detail responses."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel

from shared.enums import AgentStepStatus


class StepResponse(BaseModel):
    id: UUID
    job_id: UUID
    step_number: int
    tool_name: str | None
    status: AgentStepStatus
    summary: str
    duration_ms: int | None
    created_at: datetime
