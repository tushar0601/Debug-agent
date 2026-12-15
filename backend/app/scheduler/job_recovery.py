"""One recovery schedule in the single V1 FastAPI process."""

import logging
from datetime import UTC

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from shared.config import BackendSettings
from shared.repositories.job_repository import JobRepository

logger = logging.getLogger(__name__)


def recover_jobs(factory: sessionmaker[Session], stale_seconds: int) -> None:
    try:
        with factory.begin() as session:
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            recovered = JobRepository(session).recover_stale(stale_seconds)
    except Exception:
        # Prevent the scheduler from logging raw DB exceptions or credentials.
        logger.error("Job recovery scan failed. The next scheduled scan will run.")
        return
    # Phase 4: a trusted worker-side cleanup mechanism can reconcile abandoned
    # resources by job ID after commit. The API has no Docker access.
    for job_id in recovered:
        logger.warning("Marked job %s FAILED after stale worker heartbeat", job_id)


def start_recovery(factory: sessionmaker[Session], settings: BackendSettings) -> BackgroundScheduler:
    scheduler = BackgroundScheduler(timezone=UTC)
    scheduler.add_job(
        recover_jobs, "interval", id="job-recovery",
        seconds=settings.job_recovery_interval_seconds,
        args=(factory, settings.job_heartbeat_stale_seconds),
        max_instances=1, coalesce=True,
    )
    scheduler.start()
    return scheduler
