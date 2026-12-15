"""Exercise PostgreSQL locks and worker commits on an empty, isolated Neon branch."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from queue import Queue
from time import monotonic
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text

from shared.database import create_database_engine, create_session_factory, get_test_database_settings
from shared.enums import AgentStepStatus, JobStatus
from shared.models import AgentStep, DebugJob, User
from shared.repositories.job_repository import JobRepository
from worker.jobs.consumer import run_once
from worker.jobs.executor import simulate

pytestmark = pytest.mark.integration


@pytest.fixture
def queue():
    engine = create_database_engine(get_test_database_settings(), direct=True)
    factory = create_session_factory(engine)
    owners = [uuid4() for _ in range(3)]
    ids = sorted(uuid4() for _ in owners)
    now = datetime.now(UTC)
    try:
        with factory.begin() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            assert session.scalar(select(func.count()).select_from(User)) == 0
            for owner in owners:
                session.add(User(id=owner, username=f"worker_{owner.hex}", password_hash="unused",
                                 daily_job_limit=3))
            session.flush()
            # The largest UUID is oldest. The other two tie on creation time.
            for index, job_id in enumerate(ids):
                session.add(DebugJob(
                    id=job_id, user_id=owners[index], repository_url="https://github.com/example/demo",
                    branch="main", issue_description="Worker simulation",
                    created_at=now - timedelta(seconds=int(index == 2)),
                ))
        try:
            yield factory, [ids[2], ids[0], ids[1]]
        finally:
            with factory.begin() as session:
                session.execute(delete(AgentStep).where(AgentStep.job_id.in_(ids)))
                session.execute(delete(DebugJob).where(DebugJob.id.in_(ids)))
                session.execute(delete(User).where(User.id.in_(owners)))
            with factory() as session:
                for model in (AgentStep, DebugJob, User):
                    assert session.scalar(select(func.count()).select_from(model)) == 0
    finally:
        engine.dispose()


def test_overlapping_claims_skip_locks_and_guard_finalization(queue):
    factory, ids = queue
    with factory.begin() as first:
        assert JobRepository(first).claim_next("first") == ids[0]
        # Keep the first claim uncommitted. A competing consumer must skip
        # the locked row even though its visible version is still PENDING.
        with factory.begin() as second:
            second.execute(text("SET LOCAL lock_timeout = '2s'"))
            repo = JobRepository(second)
            assert repo.claim_next("second") == ids[1]
            assert repo.claim_next("third") == ids[2]
            assert repo.claim_next("fourth") is None

    with factory.begin() as session:
        repo = JobRepository(session)
        assert not repo.lock_owned_running(ids[0], "second")
        assert not repo.finish(ids[0], "second", summary="wrong", error=None)
        assert repo.finish(ids[0], "first", summary="simulation", error=None)
        assert not repo.finish(ids[0], "first", summary=None, error="late")
        assert not repo.lock_owned_running(ids[0], "first")
        assert repo.claim_next("fourth") is None
        assert session.get(DebugJob, ids[0]).status == JobStatus.COMPLETED


def test_execution_visibility_failure_and_no_retry(queue):
    factory, ids = queue

    def observed(job_id):
        assert job_id == ids[0]
        for index, result in enumerate(simulate(job_id)):
            # Only the observer checks out a connection. A fresh session sees
            # committed progress and can lock the job immediately.
            assert factory.kw["bind"].pool.checkedout() == 0
            with factory.begin() as observer:
                job = observer.get(DebugJob, job_id, with_for_update={"nowait": True})
                assert job.status == JobStatus.RUNNING and job.worker_id == "probe"
                assert job.started_at == job.heartbeat_at and job.started_at is not None
                assert len(job.steps) == index
            yield result

    assert run_once(factory, "probe", observed)
    assert run_once(factory, "probe", partial(simulate, fail_at=2))

    def lose_ownership(job_id):
        with factory.begin() as session:
            session.get(DebugJob, job_id).worker_id = "replacement"
        yield from simulate(job_id)

    assert run_once(factory, "probe", lose_ownership)
    assert not run_once(factory, "probe")
    with factory() as session:
        success, failure, replaced = [session.get(DebugJob, job_id) for job_id in ids]
        assert success.status == JobStatus.COMPLETED and success.completed_at >= success.started_at
        assert "Simulation" in success.final_summary and success.final_patch is None
        assert success.test_results is None and success.input_tokens == success.output_tokens == 0
        assert [step.step_number for step in success.steps] == [1, 2, 3]
        assert all(step.status == AgentStepStatus.COMPLETED and step.duration_ms >= 0
                   and step.tool_input["simulated"] for step in success.steps)
        assert failure.status == JobStatus.FAILED and failure.completed_at is not None
        assert failure.error_message and failure.final_summary is None
        assert [step.status for step in failure.steps] == [AgentStepStatus.COMPLETED, AgentStepStatus.FAILED]
        assert replaced.status == JobStatus.RUNNING and replaced.worker_id == "replacement"
        assert replaced.completed_at is None and not replaced.steps


def test_timeout_and_terminal_protection(queue):
    factory, ids = queue
    assert run_once(factory, "probe", timeout_seconds=1)
    assert run_once(factory, "probe", partial(simulate, fail_at=1))
    with factory.begin() as session:
        job = session.get(DebugJob, ids[0])
        assert job.status == JobStatus.TIMED_OUT and job.completed_at >= job.started_at
        assert job.error_message == "Job timed out" and job.final_summary is None
        assert not job.steps
        repo = JobRepository(session)
        assert repo.request_cancel(job.id, owner_id=None) is None
        assert repo.request_cancel(ids[1], owner_id=None) is None
        assert session.get(DebugJob, ids[1]).status == JobStatus.FAILED
        assert repo.finish(job.id, "probe", summary="late", error=None) is None


def wait_for_contender(session, contenders):
    # Ensure the competing statement is actually waiting for our row lock.
    pid = contenders.get(timeout=10)
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if session.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
            return
    pytest.fail("Concurrent transaction did not contend for the job row")


def test_cancellation_claim_and_completion_races(queue):
    factory, ids = queue
    contenders = Queue()

    def cancel(job_id):
        with factory.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '15s'"))
            contenders.put(session.scalar(text('SELECT pg_backend_pid()')))
            job = JobRepository(session).request_cancel(job_id, owner_id=None)
            return job.status if job else None

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as session:
            assert JobRepository(session).claim_next("worker") == ids[0]
            request = pool.submit(cancel, ids[0])
            wait_for_contender(session, contenders)
        assert request.result() == JobStatus.RUNNING
        with factory.begin() as session:
            repo = JobRepository(session)
            assert repo.finish(ids[0], "worker", summary="late", error=None) == JobStatus.CANCELLED
            assert session.get(DebugJob, ids[0]).final_summary is None
            assert repo.claim_next("worker") == ids[1]
        with factory.begin() as session:
            repo = JobRepository(session)
            assert repo.finish(ids[1], "worker", summary="success", error=None) == JobStatus.COMPLETED
            request = pool.submit(cancel, ids[1])
            wait_for_contender(session, contenders)
        assert request.result() is None
        with factory.begin() as session:
            job = session.get(DebugJob, ids[1])
            assert job.status == JobStatus.COMPLETED and not job.cancel_requested
            assert job.final_summary == "success"
            assert JobRepository(session).request_cancel(ids[2], owner_id=None).status == JobStatus.CANCELLED
            with factory.begin() as contender:
                assert JobRepository(contender).claim_next("other") is None



def test_recovery_skips_healthy_and_pending_and_rechecks_concurrent_heartbeat(queue):
    factory, ids = queue
    with factory.begin() as session:
        repo = JobRepository(session)
        assert repo.claim_next("healthy") == ids[0]
        assert repo.claim_next("stale") == ids[1]
        old = datetime.now(UTC) - timedelta(minutes=10)
        for job_id in ids:
            session.get(DebugJob, job_id).heartbeat_at = old
    contenders = Queue()

    def recover():
        with factory.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '15s'"))
            contenders.put(session.scalar(text("SELECT pg_backend_pid()")))
            return JobRepository(session).recover_stale(60)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with factory.begin() as session:
            repo = JobRepository(session)
            assert not repo.heartbeat(ids[0], "wrong-worker")
            assert repo.heartbeat(ids[0], "healthy")
            scan = pool.submit(recover)
            wait_for_contender(session, contenders)
        assert scan.result() == [ids[1]]

    with factory.begin() as session:
        repo = JobRepository(session)
        assert repo.recover_stale(60) == []
        healthy, failed, pending = [session.get(DebugJob, job_id) for job_id in ids]
        assert healthy.status == JobStatus.RUNNING
        assert failed.status == JobStatus.FAILED and failed.completed_at
        assert pending.status == JobStatus.PENDING
        assert not repo.heartbeat(ids[1], "stale")
        assert repo.finish(ids[1], "stale", summary="late", error=None) is None
