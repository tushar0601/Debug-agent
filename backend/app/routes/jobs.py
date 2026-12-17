"""Authenticated job submission and owner-scoped history."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse

from backend.app.core.dependencies import (
    get_auth_settings, get_current_user, get_job_repository, owner_filter,
)
from backend.app.schemas.jobs import CreateJob, JobDetail, JobPage
from backend.app.services import job_service
from backend.app.services.auth_service import AuthenticationError
from shared.config import BackendSettings
from shared.enums import JobStatus
from shared.models import DebugJob, User
from shared.repositories.job_repository import ActiveJobError, JobRepository

router = APIRouter(prefix="/jobs", tags=["jobs"])
Repository = Annotated[JobRepository, Depends(get_job_repository)]
CurrentUser = Annotated[User, Depends(get_current_user)]
OwnerFilter = Annotated[UUID | None, Depends(owner_filter)]


@router.post("", status_code=201)
def create_job(body: CreateJob, user: CurrentUser, repository: Repository,
               settings: Annotated[BackendSettings, Depends(get_auth_settings)]) -> JobDetail:
    if settings.job_execution_mode == "sandbox":
        try:
            settings.require_reviewed_commit(body.repository_url, body.branch)
        except ValueError:
            raise HTTPException(422, "Repository or branch is not approved") from None
    if len(body.issue_description) > settings.max_issue_description_length:
        raise HTTPException(422, "Invalid request")
    try:
        return job_service.submit_job(repository, user.id, body)
    except AuthenticationError:
        raise HTTPException(401, "Not authenticated") from None
    except job_service.DailyQuotaError:
        raise HTTPException(429, "Daily job limit reached") from None
    except ActiveJobError:
        raise HTTPException(409, "An active job already exists") from None


@router.post("/{id}/cancel", responses={
    202: {"model": JobDetail, "description": "Cancellation requested for running job"},
    409: {"description": "Job already terminal"},
})
def cancel_job(id: UUID, owner_id: OwnerFilter, repository: Repository, response: Response) -> JobDetail:
    try:
        job = job_service.cancel_job(repository, id, owner_id)
    except job_service.TerminalJobError:
        raise HTTPException(409, "Job is already terminal") from None
    if job is None:
        raise HTTPException(404, "Job not found")
    if job.status == JobStatus.RUNNING:
        response.status_code = 202
    return job


@router.get("")
def list_jobs(owner_id: OwnerFilter, repository: Repository, status: JobStatus | None = None,
              limit: int = Query(20, ge=1, le=100),
              offset: int = Query(0, ge=0, le=9_223_372_036_854_775_807)) -> JobPage:
    items, total = repository.page(owner_id=owner_id, status=status, limit=limit, offset=offset)
    return JobPage(items=items, total=total, limit=limit, offset=offset)


def visible_job(id: UUID, owner_id: OwnerFilter, repository: Repository) -> DebugJob:
    job = repository.get_by_id(id, owner_id=owner_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


VisibleJob = Annotated[DebugJob, Depends(visible_job)]


@router.get("/{id}")
def get_job(job: VisibleJob) -> JobDetail:
    return job_service.job_detail(job)


@router.get("/{id}/patch", response_class=PlainTextResponse, responses={
    404: {"description": "Job not found or patch unavailable"},
})
def download_patch(job: VisibleJob) -> PlainTextResponse:
    """Download the stored Git patch when job detail reports patch_available."""
    patch = job_service.available_patch(job)
    if patch is None:
        raise HTTPException(404, "Patch not available")
    # The attachment name only uses a UUID. No filesystem paths are resolved.
    return PlainTextResponse(patch, headers={
        "Content-Disposition": f'attachment; filename="debugagent-{job.id}.patch"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })
