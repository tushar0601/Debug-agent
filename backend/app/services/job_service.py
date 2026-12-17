"""Submission policy and safe projections of persisted execution results."""

from datetime import UTC, datetime
from uuid import UUID

from backend.app.schemas.jobs import CreateJob, JobDetail, JobSummary
from backend.app.services.auth_service import AuthenticationError, account_is_available
from shared.enums import JobFailure, JobStatus
from shared.models import DebugJob
from shared.repositories.job_repository import ActiveJobError, JobRepository
from shared.repositories.user_repository import UserRepository


class DailyQuotaError(ValueError):
    """The account has used its UTC calendar day allowance."""


class TerminalJobError(ValueError):
    """A terminal job cannot be cancelled."""


def cancel_job(repository: JobRepository, job_id: UUID, owner_id: UUID | None) -> JobDetail | None:
    try:
        job = repository.request_cancel(job_id, owner_id=owner_id)
        if job is None:
            if repository.is_visible(job_id, owner_id=owner_id):
                raise TerminalJobError
            repository.session.rollback()
            return None
        result = job_detail(job)
        repository.session.commit()
        return result
    except Exception:
        repository.session.rollback()
        raise


def available_patch(job: DebugJob) -> str | None:
    """Preserve the original diff, including whitespace and final newline."""
    patch = job.final_patch
    return patch if patch and not patch.isspace() else None


def job_detail(job: DebugJob) -> JobDetail:
    # Only publish counts from test evidence, never raw logs or exception text.
    counts = None
    if isinstance(job.test_results, dict):
        counts = {key: value for key, value in job.test_results.items()
                  if key in {"passed", "failed", "skipped", "errors"}
                  and type(value) is int and value >= 0}
    safe_error = (job.error_message if job.error_message in {item.value for item in JobFailure}
                  else JobFailure.EXECUTION.value)
    errors = {JobStatus.FAILED: safe_error, JobStatus.TIMED_OUT: "Job timed out"}
    return JobDetail(
        **JobSummary.model_validate(job).model_dump(),
        issue_description=job.issue_description, commit_sha=job.commit_sha,
        input_tokens=job.input_tokens, output_tokens=job.output_tokens,
        final_summary=job.final_summary, test_results=counts,
        error_message=errors.get(job.status), patch_available=available_patch(job) is not None,
    )


def submit_job(repository: JobRepository, user_id: UUID, body: CreateJob) -> JobDetail:
    # Authentication opened this request's transaction. Refresh the cached account
    # under lock so a concurrent quota change or deactivation takes effect.
    session = repository.session
    try:
        owner = UserRepository(session).get_for_update(user_id)
        if not account_is_available(owner):
            raise AuthenticationError
        # Use one instant after lock acquisition for both quota and insertion,
        # even if a submission waited across UTC midnight.
        now = datetime.now(UTC)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if repository.count_submissions(user_id, midnight) >= owner.daily_job_limit:
            raise DailyQuotaError
        if repository.has_active(user_id):
            raise ActiveJobError
        job = repository.create(user_id=user_id, submitted_at=now, **body.model_dump())
        result = job_detail(job)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise
