"""Real PostgreSQL authorization, quota and concurrent submission checks."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text

from backend.app.core.security import create_access_token
from backend.main import app
from shared.config import BackendSettings
from shared.database import create_database_engine, create_session_factory, get_test_database_settings
from shared.enums import JobStatus, UserRole
from shared.models import DebugJob, User
from shared.repositories.job_repository import JobRepository
from shared.repositories.user_repository import UserRepository
from worker.jobs.consumer import run_once
from worker.jobs.executor import StepResult

pytestmark = pytest.mark.integration
URL = "/api/v1/jobs"
ORIGIN = "http://localhost:8000"
BODY = {"repository_url": "https://github.com/example/demo", "issue_description": "Example issue"}


@pytest.fixture
def client(monkeypatch):
    settings = BackendSettings(
        database_url=get_test_database_settings().database_url, _env_file=None,
        jwt_secret_key="isolated-jobs-test-key-" * 4, auth_cookie_secure=False,
        allowed_origins=[ORIGIN],
    )
    monkeypatch.setattr("backend.main.get_backend_settings", lambda: settings)
    with TestClient(app, headers={"Origin": ORIGIN}) as api:
        yield api


def authenticate(client, account):
    settings = app.state.settings
    client.cookies.set(settings.auth_cookie_name, create_access_token(account.id, account.role, settings))


def test_job_visibility_and_utc_quota(client, user_factory):
    app.state.session_factory = user_factory
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    with user_factory.begin() as session:
        users = UserRepository(session)
        owner = users.create(username="owner", password_hash="unused", daily_job_limit=5)
        admin = users.create(username="admin", password_hash="unused", daily_job_limit=0, role=UserRole.ADMIN)
        other = users.create(username="other", password_hash="unused", daily_job_limit=3)
        for index, status in enumerate([JobStatus.COMPLETED, JobStatus.FAILED,
                                        JobStatus.CANCELLED, JobStatus.TIMED_OUT]):
            session.add(DebugJob(**BODY, user_id=owner.id, branch="main", status=status,
                                 created_at=today + timedelta(microseconds=index)))
        session.add(DebugJob(**BODY, user_id=owner.id, branch="main", status=JobStatus.FAILED,
                             created_at=today - timedelta(microseconds=1)))
    authenticate(client, owner)
    created = client.post(URL, json=BODY)
    assert created.status_code == 201
    data = created.json()
    assert data["status"] == "PENDING" and data["branch"] == "main"
    assert data["user_id"] == str(owner.id)
    path = f"{URL}/{data['id']}"
    assert client.get(path).json() == data
    assert client.post(URL, json=BODY).status_code == 429
    first = client.get(URL, params={"limit": 1}).json()
    assert first["total"] == 6 and first["items"][0]["id"] == data["id"]
    second = client.get(URL, params={"limit": 1, "offset": 1}).json()
    assert second["items"][0]["status"] == "TIMED_OUT"
    assert client.get(URL, params={"status": "FAILED"}).json()["total"] == 2

    authenticate(client, other)
    assert client.get(path).status_code == 404
    assert client.get(URL).json()["total"] == 0
    assert client.get(URL, params={"status": "FAILED"}).json()["items"] == []
    assert client.post(URL, json=BODY).status_code == 201
    assert client.post(URL, json=BODY).status_code == 409

    authenticate(client, admin)
    assert client.get(path).json() == data
    assert client.get(URL).json()["total"] == 7
    assert client.post(URL, json=BODY).status_code == 429


def test_concurrent_submissions_serialize_on_user(client, monkeypatch):
    # Two real connections must see each other's commits. A single outer
    # rollback transaction cannot demonstrate PostgreSQL row-lock behavior.
    engine = create_database_engine(get_test_database_settings(), direct=True)
    factory = create_session_factory(engine)
    app.state.session_factory = factory
    owner_id = uuid4()
    owner = User(id=owner_id, username=f"test_{owner_id.hex}", password_hash="unused",
                 role=UserRole.USER, daily_job_limit=1, is_active=True)
    try:
        with factory.begin() as session:
            assert session.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            assert session.scalar(select(func.count()).select_from(User)) == 0
            session.add(owner)
        try:
            authenticate(client, owner)
            gate = Barrier(2, timeout=15)
            lock_user = UserRepository.get_for_update

            def simultaneous_lock(repo, user_id):
                gate.wait()
                return lock_user(repo, user_id)

            monkeypatch.setattr(UserRepository, "get_for_update", simultaneous_lock)
            with ThreadPoolExecutor(max_workers=2) as pool:
                requests = [pool.submit(client.post, URL, json=BODY) for _ in range(2)]
                assert sorted(r.result().status_code for r in requests) == [201, 429]
            with factory() as session:
                jobs, total = JobRepository(session).page(owner_id=owner_id, status=None, limit=10, offset=0)
                assert total == 1 and jobs[0].status == JobStatus.PENDING
        finally:
            with factory.begin() as session:
                session.execute(delete(DebugJob).where(DebugJob.user_id == owner_id))
                session.execute(delete(User).where(User.id == owner_id))
            with factory() as session:
                assert session.get(User, owner_id) is None
                assert session.scalar(select(DebugJob.id).where(DebugJob.user_id == owner_id)) is None
    finally:
        engine.dispose()



def test_worker_progress_polling_and_access(client, user_factory):
    app.state.session_factory = user_factory
    with user_factory.begin() as session:
        users = UserRepository(session)
        owner = users.create(username="owner", password_hash="unused", daily_job_limit=3)
        other = users.create(username="other", password_hash="unused", daily_job_limit=3)
        admin = users.create(username="admin", password_hash="unused", daily_job_limit=0, role=UserRole.ADMIN)
    authenticate(client, owner)
    created = client.post(URL, json=BODY)
    assert created.status_code == 201
    job_id = created.json()["id"]
    path = f"{URL}/{job_id}/steps"
    assert client.get(path).json() == []

    def progress(claimed):
        assert str(claimed) == job_id
        yield StepResult("simulate_preparation", "private summary", 20)
        first = client.get(path).json()
        assert [row["step_number"] for row in first] == [1]
        assert "private" not in str(first)
        assert client.get(path, params={"after_step_index": 1}).json() == []
        yield StepResult("simulate_investigation", "private", 30)
        yield StepResult("simulate_verification", "private", 40, failed=True)

    assert run_once(user_factory, "progress-probe", progress)
    timeline = client.get(path)
    assert timeline.status_code == 200 and timeline.headers["cache-control"] == "no-store"
    rows = timeline.json()
    assert [row["step_number"] for row in rows] == [1, 2, 3]
    assert [row["status"] for row in rows] == ["COMPLETED", "COMPLETED", "FAILED"]
    assert rows[-1]["summary"] == "Simulated verification failed."
    assert "private" not in timeline.text
    assert client.get(path, params={"after_step_index": 1}).json() == rows[1:]
    assert client.get(path, params={"after_step_index": 3}).json() == []
    detail = f"{path}/{rows[0]['id']}"
    assert client.get(detail).json() == rows[0]
    assert client.get(f"{path}/{uuid4()}").status_code == 404

    # Same owner, different job. Access to both cannot bypass the parent check.
    sibling = client.post(URL, json=BODY)
    assert sibling.status_code == 201
    mismatch = f"{URL}/{sibling.json()['id']}/steps/{rows[0]['id']}"
    assert client.get(mismatch).status_code == 404
    authenticate(client, other)
    assert client.get(path).status_code == client.get(detail).status_code == 404
    authenticate(client, admin)
    assert client.get(path).json() == rows
    assert client.get(detail).json() == rows[0]
    assert client.get(mismatch).status_code == 404


def test_api_pending_and_running_cancellation(client, user_factory):
    app.state.session_factory = user_factory
    with user_factory.begin() as session:
        users = UserRepository(session)
        owner = users.create(username="owner", password_hash="unused", daily_job_limit=2)
        outsider = users.create(username="other", password_hash="unused", daily_job_limit=3)
        admin = users.create(username="admin", password_hash="unused", daily_job_limit=0, role=UserRole.ADMIN)
    authenticate(client, owner)
    first = client.post(URL, json=BODY).json()["id"]
    cancel = f"{URL}/{first}/cancel"
    authenticate(client, outsider)
    assert client.post(cancel).status_code == 404
    authenticate(client, owner)
    pending = client.post(cancel)
    assert pending.status_code == 200
    assert pending.json()["status"] == "CANCELLED" and pending.json()["completed_at"]
    assert pending.json()["started_at"] is None
    assert client.post(cancel).status_code == 409
    assert not run_once(user_factory, "probe")

    second = client.post(URL, json=BODY).json()["id"]
    path = f"{URL}/{second}"
    authenticate(client, admin)
    stopped = []

    def interrupt(job_id):
        try:
            yield StepResult("simulate_preparation", "first", 1)
            for _ in range(2):
                response = client.post(path + "/cancel")
                assert response.status_code == 202
                assert response.json()["status"] == "RUNNING" and response.json()["cancel_requested"]
            yield StepResult("simulate_investigation", "discarded", 1)
            stopped.append("unexpected continuation")
        finally:
            stopped.append("closed")

    assert run_once(user_factory, "probe", interrupt)
    assert stopped == ["closed"]
    result = client.get(path).json()
    assert result["status"] == "CANCELLED" and result["completed_at"]
    assert result["final_summary"] is None and result["error_message"] is None
    assert len(client.get(path + "/steps").json()) == 1
    assert client.post(path + "/cancel").status_code == 409
    authenticate(client, owner)
    assert client.post(URL, json=BODY).status_code == 429


def test_deadline_is_visible_through_job_api(client, user_factory):
    app.state.session_factory = user_factory
    with user_factory.begin() as session:
        owner = UserRepository(session).create(username="owner", password_hash="unused", daily_job_limit=2)
    authenticate(client, owner)
    path = f"{URL}/{client.post(URL, json=BODY).json()['id']}"
    assert run_once(user_factory, "test-timeout", timeout_seconds=1)
    result = client.get(path).json()
    assert result["status"] == "TIMED_OUT" and result["error_message"] == "Job timed out"
    assert result["completed_at"] and result["final_summary"] is None
    assert client.post(path + "/cancel").status_code == 409
    assert client.get(path).json() == result
    assert client.post(URL, json=BODY).status_code == 201


def test_patch_download_and_job_results(client, user_factory):
    """Only this rollback-only fixture creates patch content. No worker generates it."""
    app.state.session_factory = user_factory
    patch = (
        "diff --git a/demo.txt b/demo.txt\n"
        "--- a/demo.txt\n+++ b/demo.txt\n@@ -1 +1 @@\n"
        "-before\n+Phase 3G test fixture only\n"
    )
    with user_factory.begin() as session:
        users = UserRepository(session)
        owner = users.create(username="owner", password_hash="unused", daily_job_limit=3)
        outsider = users.create(username="other", password_hash="unused", daily_job_limit=3)
        admin = users.create(username="admin", password_hash="unused", daily_job_limit=0, role=UserRole.ADMIN)
        result = DebugJob(**BODY, user_id=owner.id, branch="main", status=JobStatus.COMPLETED,
                          final_patch=patch, final_summary="Phase 3G fixture only",
                          test_results={"passed": 2, "failed": 0, "logs": "private log"})
        session.add(result)
    path = f"{URL}/{result.id}"
    authenticate(client, owner)
    detail = client.get(path).json()
    assert detail["patch_available"] and detail["test_results"] == {"passed": 2, "failed": 0}
    assert "final_patch" not in detail and "private log" not in str(detail)
    assert "Phase 3G test fixture only" not in client.get(URL).text
    download = client.get(path + "/patch")
    assert download.status_code == 200 and download.content == patch.encode()
    assert download.headers["content-disposition"] == f'attachment; filename="debugagent-{result.id}.patch"'
    pending = client.post(URL, json=BODY).json()
    assert pending["patch_available"] is False
    assert client.get(f"{URL}/{pending['id']}/patch").status_code == 404

    authenticate(client, outsider)
    denied = client.get(path + "/patch")
    missing = client.get(f"{URL}/{uuid4()}/patch")
    assert denied.status_code == missing.status_code == 404
    assert denied.content == missing.content and "content-disposition" not in denied.headers
    authenticate(client, admin)
    assert client.get(path + "/patch").content == patch.encode()


@pytest.mark.docker_integration
@pytest.mark.skipif(os.getenv("RUN_DOCKER_TESTS") != "1", reason="requires local Docker images")
def test_download_generated_calculator_patch(client, user_factory):
    """Opt in to both Docker and the isolated Neon branch. Roll back all rows."""
    from uuid import UUID

    from worker.tests.patch_demo import run_demo

    app.state.session_factory = user_factory
    with user_factory.begin() as session:
        owner = UserRepository(session).create(username="fixture", password_hash="unused", daily_job_limit=1)
    authenticate(client, owner)
    response = client.post(URL, json=dict(repository_url="https://github.com/example/calculator",
                                          branch="main", issue_description="Predefined calculator demonstration"))
    assert response.status_code == 201
    job_id = UUID(response.json()["id"])
    sha = run_demo("baseline", job_id)
    commit = sha.decode("ascii")
    with user_factory.begin() as session:
        jobs = JobRepository(session)
        assert jobs.claim_next("fixture") == job_id
        assert jobs.record_commit(job_id, "fixture", commit)
    generated = run_demo("generate", job_id, sha)
    patch = generated.decode("utf-8")
    with user_factory.begin() as session:
        jobs = JobRepository(session)
        assert not jobs.record_patch(job_id, "stale", commit, patch)
        assert not jobs.record_patch(job_id, "fixture", "0" * 40, patch)
        assert jobs.record_patch(job_id, "fixture", commit, patch)
        assert not jobs.record_patch(job_id, "fixture", commit, "replacement")
        assert jobs.finish(job_id, "fixture", summary="Predefined calculator edit", error=None) == JobStatus.COMPLETED
    downloaded = client.get(f"{URL}/{job_id}/patch")
    assert downloaded.status_code == 200
    assert downloaded.content == generated
    assert run_demo("apply", job_id, downloaded.content) == sha
