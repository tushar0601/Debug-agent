"""Start one sequential worker from the repository root with python -m worker.main."""

import logging
import signal
from threading import Event
from uuid import uuid4

from pydantic import ValidationError

from shared.config import get_worker_settings
from shared.database import create_database_engine, create_session_factory
from worker.jobs.consumer import consume

logger = logging.getLogger(__name__)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = get_worker_settings()
    except ValidationError:
        logger.error("Invalid worker settings. Check DATABASE_URL and worker timing values.")
        return 1

    stop = Event()

    def request_stop(signum, frame):
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    worker_id = str(uuid4())
    engine = create_database_engine(settings)
    try:
        logger.info("%s worker %s started", settings.job_execution_mode, worker_id)
        consume(create_session_factory(engine), worker_id, settings.worker_poll_interval_seconds, stop,
                timeout_seconds=settings.job_timeout_seconds,
                heartbeat_seconds=settings.worker_heartbeat_interval_seconds, settings=settings)
    finally:
        engine.dispose()
        logger.info("Worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
