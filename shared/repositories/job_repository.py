"""Job queries and writes. The calling service owns the transaction."""

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import case, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared.enums import JobStatus
from shared.models import DebugJob


class ActiveJobError(ValueError):
    """The owner already has a pending or running job."""


class JobRepository:
    def __init__(self, session: Session):
        self.session = session

    def claim_next(self, worker_id: str) -> UUID | None:
        """Lock and transition the oldest available row in the caller's transaction."""
        query = (select(DebugJob.id)
                 .where(DebugJob.status == JobStatus.PENDING, DebugJob.cancel_requested.is_(False))
                 .order_by(DebugJob.created_at, DebugJob.id)
                 .limit(1).with_for_update(skip_locked=True))
        job_id = self.session.scalar(query)
        if job_id is None:
            return None
        self.session.execute(
            update(DebugJob).where(DebugJob.id == job_id)
            .values(status=JobStatus.RUNNING, worker_id=worker_id,
                    started_at=func.now(), heartbeat_at=func.now())
        )
        return job_id

    def record_commit(self, job_id: UUID, worker_id: str, sha: str) -> bool:
        """Fence recovered/cancelled jobs and never replace a recorded baseline."""
        statement = (update(DebugJob)
                     .where(DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                            DebugJob.worker_id == worker_id, DebugJob.cancel_requested.is_(False),
                            DebugJob.commit_sha.is_(None))
                     .values(commit_sha=sha, updated_at=func.clock_timestamp())
                     .returning(DebugJob.id))
        return self.session.scalar(statement) is not None

    def record_container(self, job_id: UUID, worker_id: str, container_id: str) -> bool:
        """Record one sandbox after preparation, before starting it."""
        statement = (update(DebugJob)
                     .where(DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                            DebugJob.worker_id == worker_id, DebugJob.cancel_requested.is_(False),
                            DebugJob.commit_sha.is_not(None), DebugJob.container_id.is_(None))
                     .values(container_id=container_id, updated_at=func.clock_timestamp())
                     .returning(DebugJob.id))
        return self.session.scalar(statement) is not None

    def record_patch(self, job_id: UUID, worker_id: str, commit_sha: str, patch: str) -> bool:
        """Persist one verified patch for the original commit, before normal cleanup."""
        if not patch.strip():
            return False
        statement = (update(DebugJob)
                     .where(DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                            DebugJob.worker_id == worker_id, DebugJob.cancel_requested.is_(False),
                            DebugJob.commit_sha == commit_sha, DebugJob.final_patch.is_(None))
                     .values(final_patch=patch, updated_at=func.clock_timestamp())
                     .returning(DebugJob.id))
        return self.session.scalar(statement) is not None

    def cancellation_state(self, job_id: UUID, worker_id: str) -> bool | None:
        return self.session.scalar(select(DebugJob.cancel_requested).where(
            DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING, DebugJob.worker_id == worker_id))

    def record_tests(self, job_id: UUID, worker_id: str, results: dict) -> bool:
        statement = (update(DebugJob)
                     .where(DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                            DebugJob.worker_id == worker_id, DebugJob.cancel_requested.is_(False))
                     .values(test_results=results, updated_at=func.clock_timestamp())
                     .returning(DebugJob.id))
        return self.session.scalar(statement) is not None

    def heartbeat(self, job_id: UUID, worker_id: str) -> bool:
        """Only the current owner of a running job can renew its heartbeat."""
        statement = (update(DebugJob)
                     .where(DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                            DebugJob.worker_id == worker_id)
                     .values(heartbeat_at=func.clock_timestamp(), updated_at=func.clock_timestamp())
                     .returning(DebugJob.id))
        return self.session.scalar(statement) is not None

    def recover_stale(self, stale_seconds: int) -> list[UUID]:
        """Use the database clock and recheck staleness in the write itself."""
        cutoff = func.statement_timestamp() - timedelta(seconds=stale_seconds)
        last_seen = func.coalesce(DebugJob.heartbeat_at, DebugJob.started_at, DebugJob.created_at)
        statement = (update(DebugJob)
                     .where(DebugJob.status == JobStatus.RUNNING, last_seen < cutoff)
                     .values(status=JobStatus.FAILED, completed_at=func.clock_timestamp(),
                             updated_at=func.clock_timestamp(), error_message="Worker heartbeat expired")
                     .returning(DebugJob.id))
        return list(self.session.scalars(statement))

    def terminal_resources(self, candidates: set[UUID]) -> dict[UUID, str | None]:
        """Unknown IDs and nonterminal rows never authorize filesystem cleanup."""
        query = select(DebugJob.id, DebugJob.container_id).where(
            DebugJob.id.in_(candidates),
            DebugJob.status.in_((JobStatus.COMPLETED, JobStatus.FAILED,
                                 JobStatus.CANCELLED, JobStatus.TIMED_OUT)),
        )
        return dict(self.session.execute(query).tuples().all())

    def request_cancel(self, job_id: UUID, *, owner_id: UUID | None) -> DebugJob | None:
        """PostgreSQL rechecks the current state if a claim or finish holds the row."""
        pending = DebugJob.status == JobStatus.PENDING
        statement = update(DebugJob).where(
            DebugJob.id == job_id,
            DebugJob.status.in_((JobStatus.PENDING, JobStatus.RUNNING)),
        )
        if owner_id is not None:
            statement = statement.where(DebugJob.user_id == owner_id)
        statement = statement.values(
            cancel_requested=True, updated_at=func.clock_timestamp(),
            status=case((pending, JobStatus.CANCELLED), else_=DebugJob.status),
            completed_at=case((pending, func.clock_timestamp()), else_=DebugJob.completed_at),
        ).returning(DebugJob)
        return self.session.scalar(statement.execution_options(populate_existing=True))

    def lock_owned_running(self, job_id: UUID, worker_id: str) -> bool:
        """Append progress only while the job is owned and still accepting work."""
        query = select(DebugJob.id).where(
            DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
            DebugJob.worker_id == worker_id, DebugJob.cancel_requested.is_(False),
        ).with_for_update()
        return self.session.scalar(query) is not None

    def finish(self, job_id: UUID, worker_id: str, *, summary: str | None, error: str | None,
               timed_out: bool = False) -> JobStatus | None:
        """Resolve a late cancellation under the same lock as the terminal write."""
        owned = (DebugJob.id == job_id, DebugJob.status == JobStatus.RUNNING,
                 DebugJob.worker_id == worker_id)
        cancelled = self.session.scalar(
            select(DebugJob.cancel_requested).where(*owned).with_for_update()
        )
        if cancelled is None:
            return None
        if cancelled:
            status = JobStatus.CANCELLED
            summary = error = None
        elif timed_out:
            status = JobStatus.TIMED_OUT
            summary, error = None, "Job timed out"
        else:
            status = JobStatus.FAILED if error is not None else JobStatus.COMPLETED
        statement = (update(DebugJob).where(*owned)
                     .values(status=status, completed_at=func.clock_timestamp(), updated_at=func.clock_timestamp(),
                             final_summary=summary, error_message=error)
                     .returning(DebugJob.status))
        return self.session.scalar(statement)

    def count_submissions(self, user_id: UUID, day_start: datetime) -> int:
        return self.session.scalar(select(func.count()).select_from(DebugJob).where(
            DebugJob.user_id == user_id,
            DebugJob.created_at >= day_start,
            DebugJob.created_at < day_start + timedelta(days=1),
        ))

    def has_active(self, user_id: UUID) -> bool:
        return bool(self.session.scalar(select(exists().where(
            DebugJob.user_id == user_id,
            DebugJob.status.in_((JobStatus.PENDING, JobStatus.RUNNING)),
        ))))

    def create(self, *, user_id: UUID, repository_url: str, branch: str,
               issue_description: str, submitted_at: datetime) -> DebugJob:
        job = DebugJob(user_id=user_id, repository_url=repository_url, branch=branch,
                       issue_description=issue_description, status=JobStatus.PENDING,
                       created_at=submitted_at, updated_at=submitted_at)
        self.session.add(job)
        try:
            self.session.flush()
        except IntegrityError as error:
            if (getattr(error.orig, "sqlstate", None) == "23505"
                    and getattr(getattr(error.orig, "diag", None), "constraint_name", None)
                    == "uq_debug_jobs_active_user"):
                raise ActiveJobError from None
            raise
        return job

    @staticmethod
    def _visible_job(job_id: UUID, owner_id: UUID | None):
        query = select(DebugJob).where(DebugJob.id == job_id)
        if owner_id is not None:
            query = query.where(DebugJob.user_id == owner_id)
        return query

    def is_visible(self, job_id: UUID, *, owner_id: UUID | None) -> bool:
        return bool(self.session.scalar(select(self._visible_job(job_id, owner_id).exists())))

    def get_by_id(self, job_id: UUID, *, owner_id: UUID | None) -> DebugJob | None:
        return self.session.scalar(self._visible_job(job_id, owner_id))

    def page(self, *, owner_id: UUID | None, status: JobStatus | None,
             limit: int, offset: int) -> tuple[list[DebugJob], int]:
        filters = []
        if owner_id is not None:
            filters.append(DebugJob.user_id == owner_id)
        if status is not None:
            filters.append(DebugJob.status == status)
        total = self.session.scalar(select(func.count()).select_from(DebugJob).where(*filters))
        query = (select(DebugJob).where(*filters)
                 .order_by(DebugJob.created_at.desc(), DebugJob.id.desc())
                 .limit(limit).offset(offset))
        return list(self.session.scalars(query)), total
