"""Independent short transactions for the lifetime of a single claim."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from shared.repositories.job_repository import JobRepository

logger = logging.getLogger(__name__)


@contextmanager
def heartbeat(factory: sessionmaker[Session], job_id: UUID, worker_id: str,
              interval: int) -> Iterator[Event]:
    stop = Event()
    lost = Event()

    def renew() -> None:
        # The claim already wrote the initial heartbeat. Never share a Session
        # with the consumer or hold a connection while waiting for a tick.
        while not stop.wait(interval):
            try:
                with factory.begin() as session:
                    session.execute(text("SET LOCAL statement_timeout = '5s'"))
                    owned = JobRepository(session).heartbeat(job_id, worker_id)
            except Exception:
                # A transient outage does not establish loss of ownership.
                # All progress and terminal writes independently check the row.
                logger.warning("Heartbeat failed for job %s", job_id)
                continue
            if not owned:
                lost.set()
                logger.warning("Heartbeat lost ownership of job %s", job_id)
                return

    thread = Thread(target=renew, name=f"heartbeat-{job_id}", daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        stop.set()
        thread.join()
