"""Exercise authenticated jobs and process recovery on a separate Neon branch."""

import os
import secrets
import subprocess
import sys
from contextlib import contextmanager
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text

from backend.app.core.security import hash_password
from backend.main import app
from shared.config import BackendSettings, ROOT_DIR
from shared.database import create_database_engine, create_session_factory, get_test_database_settings
from shared.enums import JobStatus, UserRole
from shared.models import AgentStep, DebugJob, User
from shared.repositories.job_repository import JobRepository

pytestmark = pytest.mark.integration
ORIGIN = "http://localhost:8000"
JOBS = "/api/v1/jobs"
BODY = {"repository_url": "https://github.com/example/demo", "issue_description": "Crash simulation"}


@contextmanager
def worker(settings):
    env = dict(os.environ, JOB_EXECUTION_MODE="simulation", DATABASE_URL=settings.database_url.get_secret_value(),
               WORKER_POLL_INTERVAL_SECONDS="1", JOB_TIMEOUT_SECONDS="60",
               WORKER_HEARTBEAT_INTERVAL_SECONDS="1", JOB_HEARTBEAT_STALE_SECONDS="5")
    with subprocess.Popen([sys.executable, "-m", "worker.main"], cwd=ROOT_DIR, env=env,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def wait_for(factory, job_id, condition, process=None):
    deadline = monotonic() + 30
    while monotonic() < deadline:
        if process is not None:
            assert process.poll() is None, "Worker exited before reaching expected state"
        with factory() as session:
            job = session.get(DebugJob, job_id)
            if condition(job):
                return job
        sleep(0.15)
    pytest.fail(f"Expected state not reached. Last job status was {job.status}")


@pytest.fixture
def live_api(monkeypatch, request):
    target = get_test_database_settings()
    settings = BackendSettings(
        database_url=target.database_url, _env_file=None,
        jwt_secret_key=secrets.token_hex(32), auth_cookie_secure=False,
        allowed_origins=[ORIGIN], worker_heartbeat_interval_seconds=1,
        job_heartbeat_stale_seconds=5, job_recovery_interval_seconds=1,
    )
    if request.node.get_closest_marker("docker_integration"):
        settings.job_execution_mode = "sandbox"
    monkeypatch.setattr("backend.main.get_backend_settings", lambda: settings)
    engine = create_database_engine(target, direct=True)
    factory = create_session_factory(engine)
    uid = uuid4()
    credentials = {"username": f"probe_{uid.hex}", "password": secrets.token_urlsafe(24)}
    password_hash = hash_password(credentials["password"])
    try:
        with factory.begin() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            assert session.scalar(select(func.count()).select_from(User)) == 0
            session.add(User(id=uid, username=credentials["username"], password_hash=password_hash,
                             daily_job_limit=2, role=UserRole.USER))
        try:
            with TestClient(app, headers={"Origin": ORIGIN}) as client:
                assert client.post(JOBS, json=BODY).status_code == 401
                login = client.post("/api/v1/auth/login", json=credentials)
                assert login.status_code == 200 and login.json()["id"] == str(uid)
                yield client, settings, factory
        finally:
            with factory.begin() as session:
                jobs = select(DebugJob.id).where(DebugJob.user_id == uid)
                session.execute(delete(AgentStep).where(AgentStep.job_id.in_(jobs)))
                session.execute(delete(DebugJob).where(DebugJob.user_id == uid))
                session.execute(delete(User).where(User.id == uid))
            with factory() as session:
                for model in (User, DebugJob, AgentStep):
                    assert session.scalar(select(func.count()).select_from(model)) == 0
    finally:
        engine.dispose()


def test_worker_crash_and_restart(live_api):
    client, settings, factory = live_api
    first = client.post(JOBS, json=BODY)
    assert first.status_code == 201
    job_id = UUID(first.json()["id"])
    with worker(settings) as process:
        running = wait_for(factory, job_id, lambda j: (
            j.status == JobStatus.RUNNING and j.heartbeat_at > j.started_at
        ), process)
        process.kill()
    with factory() as session:
        stopped = session.get(DebugJob, job_id)
        assert stopped.status == JobStatus.RUNNING
    failed = wait_for(factory, job_id, lambda j: j.status == JobStatus.FAILED)
    assert failed.heartbeat_at == stopped.heartbeat_at
    assert (failed.completed_at - failed.heartbeat_at).total_seconds() >= 5
    assert failed.error_message == "Worker heartbeat expired"
    assert client.get(f"{JOBS}/{job_id}").json()["status"] == "FAILED"
    with factory.begin() as session:
        repo = JobRepository(session)
        assert not repo.heartbeat(job_id, running.worker_id)
        assert not repo.lock_owned_running(job_id, running.worker_id)
        assert repo.finish(job_id, running.worker_id, summary="late", error=None) is None
    second = client.post(JOBS, json=BODY)
    assert second.status_code == 201
    with worker(settings) as restarted:
        done = wait_for(factory, UUID(second.json()["id"]),
                        lambda j: j.status == JobStatus.COMPLETED, restarted)
        assert done.worker_id != running.worker_id
        with factory() as session:
            original = session.get(DebugJob, job_id)
            assert original.status == JobStatus.FAILED
            assert original.completed_at == failed.completed_at
            assert original.worker_id == running.worker_id


def test_authenticated_job_lifecycle(live_api):
    """Use only HTTP responses to follow a separately running worker."""
    client, settings, _ = live_api
    invalid = BODY | {"repository_url": "https://example.com/not/github"}
    assert client.post(JOBS, json=invalid).status_code == 422
    created = client.post(JOBS, json=BODY | {"issue_description": "Lifecycle simulation"})
    assert created.status_code == 201 and created.json()["status"] == "PENDING"
    job_id = created.json()["id"]
    path = f"{JOBS}/{job_id}"
    assert client.get(f"{path}/steps").json() == []
    assert client.post(JOBS, json=BODY).status_code == 409

    timeline = []
    cursor = 0
    with worker(settings) as process:
        deadline = monotonic() + 45
        while monotonic() < deadline:
            assert process.poll() is None, "Worker stopped unexpectedly"
            response = client.get(path)
            assert response.status_code == 200
            detail = response.json()
            assert detail["status"] in {"PENDING", "RUNNING", "COMPLETED"}
            # Fetch progress even on the terminal poll so the last step is included.
            progress = client.get(f"{path}/steps", params={"after_step_index": cursor})
            assert progress.status_code == 200
            for step in progress.json():
                assert step["job_id"] == job_id and step["step_number"] == cursor + 1
                cursor = step["step_number"]
                timeline.append(step)
            if detail["status"] == "COMPLETED":
                break
            sleep(0.25)
        else:
            pytest.fail("Simulation did not finish within 45 seconds")

    assert detail["started_at"] and detail["completed_at"]
    assert detail["final_summary"].startswith("Simulation completed")
    assert detail["error_message"] is None and detail["test_results"] is None
    assert detail["patch_available"] is False
    assert client.get(f"{path}/patch").status_code == 404
    assert [step["tool_name"] for step in timeline] == [
        "simulate_preparation", "simulate_investigation", "simulate_verification",
    ]
    assert all(step["status"] == "COMPLETED" for step in timeline)
    assert client.get(f"{path}/steps").json() == timeline
    assert client.get(f"{path}/steps/{timeline[-1]['id']}").json() == timeline[-1]
    assert client.get(f"{path}/steps?after_step_index={cursor}").json() == []
    history = client.get(JOBS, params={"status": "COMPLETED", "limit": 1}).json()
    assert history["total"] == 1 and history["items"][0]["id"] == job_id
    assert client.post(f"{path}/cancel").status_code == 409
    assert client.post("/api/v1/auth/logout").status_code == 204
    assert client.get(path).status_code == 401
    assert client.get(f"{path}/steps").status_code == 401


@pytest.mark.docker_integration
@pytest.mark.skipif(os.getenv("RUN_DOCKER_TESTS") != "1", reason="requires local Docker images")
def test_sandbox_queue_and_abandoned_container(live_api):
    from shared.config import ReviewedRepository
    from worker.tests.patch_demo import run_demo

    client, settings, factory = live_api
    assert app.state.recovery_scheduler is None
    body = BODY | {"repository_url": "https://github.com/example/calculator"}
    assert client.post(JOBS, json=body).status_code == 422
    sha = run_demo("baseline", uuid4())
    settings.allowed_repositories = [ReviewedRepository(
        repository_url=body["repository_url"], branch="main", commit_sha=sha.decode())]
    created = client.post(JOBS, json=body)
    assert created.status_code == 201
    job_id = UUID(created.json()["id"])
    target = settings.database_url.get_secret_value().encode()
    assert run_demo("queue", job_id, target) == b"done"
    path = f"{JOBS}/{job_id}"
    result = client.get(path).json()
    assert result["status"] == "COMPLETED", (result["error_message"],
        [(s["tool_name"], s["status"]) for s in client.get(path + "/steps").json()])
    assert result["test_results"]["passed"] == 1
    assert result["commit_sha"] == sha.decode()
    assert [s["tool_name"] for s in client.get(path + "/steps").json()] == [
        "clone_repository", "prepare_repository", "create_sandbox", "run_tests",
        "demo_edit", "verify_tests", "generate_patch", "cleanup"]
    download = client.get(path + "/patch")
    assert download.status_code == 200 and run_demo("apply", job_id, download.content) == sha

    second = client.post(JOBS, json=body)
    assert second.status_code == 201
    crashed = UUID(second.json()["id"])
    with factory.begin() as session:
        assert JobRepository(session).claim_next("crashed") == crashed
    try:
        run_demo("orphan", crashed)
        assert (ROOT_DIR / "workspaces" / str(crashed)).is_dir()
    finally:
        with factory.begin() as session:
            session.execute(text("UPDATE debug_jobs SET heartbeat_at = now() - interval '10 minutes' "
                                 "WHERE id = :job"), {"job": crashed})
        assert run_demo("recover", crashed, target) == b"done"
    with factory.begin() as session:
        job = session.get(DebugJob, crashed)
        assert job.status == JobStatus.FAILED and job.container_id is None
        assert not JobRepository(session).record_commit(crashed, "crashed", "f" * 40)
        assert JobRepository(session).claim_next("retry") is None
    assert client.get(path + "/patch").content == download.content
