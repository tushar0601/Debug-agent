"""Read-only polling endpoints for a visible job's execution timeline."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from backend.app.core.dependencies import (
    get_agent_step_repository, get_job_repository, owner_filter,
)
from backend.app.schemas.agent_steps import StepResponse
from backend.app.services.agent_step_service import public_step
from shared.repositories.agent_step_repository import AgentStepRepository
from shared.repositories.job_repository import JobRepository

router = APIRouter(prefix="/jobs/{id}/steps", tags=["agent steps"])
Steps = Annotated[AgentStepRepository, Depends(get_agent_step_repository)]


def visible_job_id(id: UUID, response: Response,
                   owner_id: Annotated[UUID | None, Depends(owner_filter)],
                   jobs: Annotated[JobRepository, Depends(get_job_repository)]) -> UUID:
    if not jobs.is_visible(id, owner_id=owner_id):
        raise HTTPException(404, "Job not found")
    response.headers["Cache-Control"] = "no-store"
    return id


VisibleJob = Annotated[UUID, Depends(visible_job_id)]


@router.get("")
def list_steps(job_id: VisibleJob, steps: Steps,
               after_step_index: int = Query(0, ge=0, le=2_147_483_647)) -> list[StepResponse]:
    return [public_step(step) for step in steps.list_after(job_id, after_step_index)]


@router.get("/{step_id}")
def get_step(job_id: VisibleJob, step_id: UUID, steps: Steps) -> StepResponse:
    step = steps.get_by_id(job_id, step_id)
    if step is None:
        raise HTTPException(404, "Step not found")
    return public_step(step)
