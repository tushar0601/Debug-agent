"""Process one claim at a time with short, independent database transactions."""

import logging
from collections.abc import Callable, Generator
from contextlib import closing
from threading import Event
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from shared.config import WorkerSettings
from shared.enums import AgentStepStatus, JobFailure
from shared.models import AgentStep
from shared.repositories.agent_step_repository import AgentStepRepository
from shared.repositories.job_repository import JobRepository
from worker.jobs.cancellation import Deadline, JobInterrupted
from worker.jobs.executor import StepResult, execute_repository, simulate
from worker.jobs.heartbeat import heartbeat

logger = logging.getLogger(__name__)

SUCCESS = "Simulation completed. No repository was modified or tests run."
FAILURE = "Simulated execution failed."


def run_once(factory: sessionmaker[Session], worker_id: str,
             execute: Callable[[UUID], Generator[StepResult, None, None]] | None = None,
             *, timeout_seconds: int = 300, heartbeat_seconds: int = 10,
             settings: WorkerSettings | None = None) -> bool:
    """Return False when no pending job was available."""
    real = settings is not None and settings.job_execution_mode == "sandbox"
    with factory.begin() as session:
        job_id = JobRepository(session).claim_next(worker_id)
        deadline = Deadline(settings.job_timeout_seconds if real else timeout_seconds)
    if job_id is None:
        return False

    logger.info("Claimed job %s for %s", job_id, "sandbox" if real else "simulation")
    number = 0

    def report(step: StepResult) -> None:
        nonlocal number
        number += 1
        with factory.begin() as session:
            record = AgentStep(
                job_id=job_id, step_number=number, tool_name=step.name,
                tool_input={"simulated": not real}, tool_output={"summary": step.summary},
                status=AgentStepStatus.FAILED if step.failed else AgentStepStatus.COMPLETED,
                duration_ms=step.duration_ms,
            )
            if not AgentStepRepository(session).append_if_owned(record, worker_id):
                deadline.interrupted.set()
                raise JobInterrupted

    summary, error = None, None
    interrupt = {"interrupt": deadline.interrupted} if real else {}
    try:
        with heartbeat(factory, job_id, worker_id, heartbeat_seconds, **interrupt) as lost:
            if real:
                result = execute_repository(factory, settings, job_id, worker_id, deadline, report)
                summary = result.summary
                error = result.failure.value if result.failure else None
            else:
                steps = execute(job_id) if execute else simulate(job_id, deadline=deadline)
                with closing(steps):
                    while not lost.is_set() and not deadline.expired():
                        step = next(steps, None)
                        if step is None or lost.is_set() or deadline.expired():
                            break
                        report(step)
                        if step.failed:
                            error = FAILURE
                            break
                summary = None if error else SUCCESS
            if lost.is_set():
                return True
    except JobInterrupted:
        # The finalizer distinguishes cancellation from stale ownership under lock.
        error = JobFailure.EXECUTION.value if real else FAILURE
    except Exception:
        logger.error("Execution or progress write failed for job %s", job_id)
        error = JobFailure.EXECUTION.value if real else FAILURE

    with factory.begin() as session:
        status = JobRepository(session).finish(
            job_id, worker_id, summary=summary, error=error, timed_out=deadline.expired(),
        )
    if status is not None:
        logger.info("Job %s %s", job_id, status.value)
    else:
        logger.warning("Skipped stale finalization of job %s", job_id)
    return True


def consume(factory: sessionmaker[Session], worker_id: str, poll_seconds: int, stop: Event,
            *, timeout_seconds: int, heartbeat_seconds: int = 10,
            settings: WorkerSettings | None = None) -> None:
    while not stop.is_set():
        try:
            if run_once(factory, worker_id, timeout_seconds=timeout_seconds, heartbeat_seconds=heartbeat_seconds,
                        settings=settings):
                continue
        except SQLAlchemyError:
            logger.error("Database operation failed. Waiting before polling again.")
        stop.wait(poll_seconds)
