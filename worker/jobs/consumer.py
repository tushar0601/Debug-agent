"""Process one claim at a time with short, independent database transactions."""

import logging
from collections.abc import Callable, Generator
from contextlib import closing
from threading import Event
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from shared.enums import AgentStepStatus
from shared.models import AgentStep
from shared.repositories.agent_step_repository import AgentStepRepository
from shared.repositories.job_repository import JobRepository
from worker.jobs.cancellation import Deadline
from worker.jobs.executor import StepResult, simulate
from worker.jobs.heartbeat import heartbeat

logger = logging.getLogger(__name__)

SUCCESS = "Simulation completed. No repository was modified or tests run."
FAILURE = "Simulated execution failed."


def run_once(factory: sessionmaker[Session], worker_id: str,
             execute: Callable[[UUID], Generator[StepResult, None, None]] | None = None,
             *, timeout_seconds: int = 300, heartbeat_seconds: int = 10) -> bool:
    """Return False when no pending job was available."""
    with factory.begin() as session:
        job_id = JobRepository(session).claim_next(worker_id)
        deadline = Deadline(timeout_seconds)
    if job_id is None:
        return False

    logger.info("Claimed job %s for simulation", job_id)
    failed = False
    try:
        # Each next() runs outside the transaction used to persist its result.
        with heartbeat(factory, job_id, worker_id, heartbeat_seconds) as lost:
            steps = execute(job_id) if execute else simulate(job_id, deadline=deadline)
            with closing(steps):
                number = 0
                while not lost.is_set() and not deadline.expired():
                    step = next(steps, None)
                    if step is None or lost.is_set() or deadline.expired():
                        break
                    number += 1
                    with factory.begin() as session:
                        record = AgentStep(
                            job_id=job_id, step_number=number, tool_name=step.name,
                            tool_input={"simulated": True}, tool_output={"summary": step.summary},
                            status=AgentStepStatus.FAILED if step.failed else AgentStepStatus.COMPLETED,
                            duration_ms=step.duration_ms,
                        )
                        if not AgentStepRepository(session).append_if_owned(record, worker_id):
                            # Cancellation or ownership loss. The locked finalizer
                            # distinguishes them and never overwrites another owner.
                            break
                    if step.failed:
                        failed = True
                        break
            if lost.is_set():
                return True
    except Exception:
        # Exception strings and tracebacks can contain connection or request data.
        logger.error("Simulation or progress write failed for job %s", job_id)
        failed = True

    with factory.begin() as session:
        status = JobRepository(session).finish(
            job_id, worker_id, summary=None if failed else SUCCESS,
            error=FAILURE if failed else None, timed_out=deadline.expired(),
        )
    if status is not None:
        logger.info("Job %s %s", job_id, status.value)
    else:
        logger.warning("Skipped stale finalization of job %s", job_id)
    return True


def consume(factory: sessionmaker[Session], worker_id: str, poll_seconds: int, stop: Event,
            *, timeout_seconds: int, heartbeat_seconds: int = 10) -> None:
    while not stop.is_set():
        try:
            if run_once(factory, worker_id, timeout_seconds=timeout_seconds, heartbeat_seconds=heartbeat_seconds):
                continue
        except SQLAlchemyError:
            logger.error("Database operation failed. Waiting before polling again.")
        stop.wait(poll_seconds)
