"""Single Compose recovery owner. Reconcile terminal jobs even after worker crashes."""

import logging
import re
import signal
from contextlib import closing
from pathlib import Path
from threading import Event
from uuid import UUID

import docker
from docker.errors import NotFound
from pydantic import ValidationError
from sqlalchemy import text

from shared.config import WatchdogSettings
from shared.database import create_database_engine, create_session_factory
from shared.repositories.job_repository import JobRepository
from worker.sandbox.docker_manager import (
    ATTEMPT_LABEL, JOB_LABEL, MANAGED_LABEL, remove_container, workspace_source,
)
from worker.sandbox.workspace_manager import remove_workspace

logger = logging.getLogger(__name__)


def _job_id(value: str) -> UUID | None:
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if str(parsed) == value else None


def _matches(container, job_id: UUID, source: str, recorded: str | None) -> bool:
    labels = container.labels
    mounts = container.attrs["Mounts"]
    return (
        (recorded is None or container.id == recorded)
        and container.name == f"debugagent-sandbox-{job_id}"
        and labels.get(MANAGED_LABEL) == "true"
        and labels.get(JOB_LABEL) == str(job_id)
        and bool(re.fullmatch("[0-9a-f]{32}", labels.get(ATTEMPT_LABEL, "")))
        and len(mounts) == 1 and mounts[0]["Type"] == "bind"
        and mounts[0]["Destination"] == "/workspace" and mounts[0]["Source"] == source
    )


def reconcile(factory, client, root: Path) -> None:
    """Only a terminal database row plus trusted resource identity permits removal."""
    base = workspace_source(client, root)
    candidates = {entry for directory in root.iterdir()
                  if (entry := _job_id(directory.name)) is not None}
    found = {}
    for container in client.containers.list(all=True, filters={"label": f"{MANAGED_LABEL}=true"}):
        job_id = _job_id(container.labels.get(JOB_LABEL, ""))
        if job_id:
            candidates.add(job_id)
            found.setdefault(job_id, set()).add(container.id)
    if not candidates:
        return
    with factory() as session:
        terminal = JobRepository(session).terminal_resources(candidates)

    for job_id, recorded in terminal.items():
        try:
            # Reinspect after the database decision. The initial inventory can race a create.
            try:
                container = client.containers.get(recorded or f"debugagent-sandbox-{job_id}")
            except NotFound:
                container = None
            if container is not None:
                source = str(base / str(job_id) / "repository")
                if (not _matches(container, job_id, source, recorded)
                        or found.get(job_id, set()) - {container.id}):
                    logger.warning("Skipped inconsistent sandbox identity for job %s", job_id)
                    continue
                remove_container(container)
            elif job_id in found:
                # A renamed container or a concurrent removal. Recheck next scan.
                continue
            remove_workspace(root, job_id)
            logger.info("Reconciled resources for job %s", job_id)
        except Exception:
            # No untrusted Docker or filesystem exception strings in logs.
            logger.error("Cleanup incomplete for job %s. Will reconcile again.", job_id)


def scan(factory, settings: WatchdogSettings) -> None:
    # Commit the ownership fence even if the daemon or filesystem is unavailable.
    try:
        with factory.begin() as session:
            session.execute(text("SET LOCAL statement_timeout = '5s'"))
            recovered = JobRepository(session).recover_stale(settings.job_heartbeat_stale_seconds)
        for job_id in recovered:
            logger.warning("Marked stale job %s FAILED", job_id)
    except Exception:
        logger.error("Recovery database scan failed. Skipping cleanup.")
        return
    try:
        with closing(docker.from_env(timeout=10)) as client:
            reconcile(factory, client, Path(settings.workspace_root))
    except Exception:
        logger.error("Resource reconciliation failed. Will reconcile again.")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = WatchdogSettings()
    except ValidationError:
        logger.error("Invalid watchdog configuration")
        return 1
    stop = Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    engine = create_database_engine(settings)
    try:
        factory = create_session_factory(engine)
        while not stop.is_set():
            scan(factory, settings)
            stop.wait(settings.job_recovery_interval_seconds)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
