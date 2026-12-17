"""Independent short transactions for the lifetime of a single claim."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread
from time import monotonic
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from shared.repositories.job_repository import JobRepository

logger = logging.getLogger(__name__)


@contextmanager
def heartbeat(factory: sessionmaker[Session], job_id: UUID, worker_id: str,
              interval: int, interrupt: Event | None = None) -> Iterator[Event]:
    stop = Event()
    lost = Event()

    def renew() -> None:
        # The claim already wrote the initial heartbeat. Never share a Session
        # with the consumer or hold a connection while waiting for a tick.
        next_renewal = monotonic() + interval
        while not stop.wait(min(interval, 2) if interrupt is not None else interval):
            try:
                with factory.begin() as session:
                    session.execute(text("SET LOCAL statement_timeout = '5s'"))
                    jobs = JobRepository(session)
                    owned = True
                    if interrupt is None or monotonic() >= next_renewal:
                        owned = jobs.heartbeat(job_id, worker_id)
                        next_renewal = monotonic() + interval
                    if interrupt is not None and owned:
                        cancelled = jobs.cancellation_state(job_id, worker_id)
                        owned = cancelled is not None
                        if cancelled:
                            interrupt.set()
            except Exception:
                # A transient outage does not establish loss of ownership.
                # All progress and terminal writes independently check the row.
                logger.warning("Heartbeat failed for job %s", job_id)
                continue
            if not owned:
                lost.set()
                if interrupt is not None:
                    interrupt.set()
                logger.warning("Heartbeat lost ownership of job %s", job_id)
                return

    thread = Thread(target=renew, name=f"heartbeat-{job_id}", daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        stop.set()
        thread.join()
