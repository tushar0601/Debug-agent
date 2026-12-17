"""Job API contracts with synthetic accounts and repository doubles."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.core.dependencies import get_job_repository, get_user_repository
from backend.app.core.security import create_access_token
from backend.main import app
from shared.enums import JobStatus, UserRole
from shared.models import DebugJob, User
from shared.repositories.job_repository import ActiveJobError, JobRepository

URL = "/api/v1/jobs"
BODY = {"repository_url": "https://github.com/Example/project", "issue_description": "Unexpected output"}


@pytest.fixture
def api():
    user = User(id=uuid4(), role=UserRole.USER, is_active=True, daily_job_limit=3)
    users = MagicMock()
    users.get_by_id.return_value = user
    jobs = MagicMock(spec=JobRepository)
    jobs.session = MagicMock()
    jobs.session.get.return_value = user
    jobs.count_submissions.return_value = 0
    jobs.has_active.return_value = False
    jobs.page.return_value = [], 0
    jobs.get_by_id.return_value = None
    app.dependency_overrides[get_user_repository] = lambda: users
    app.dependency_overrides[get_job_repository] = lambda: jobs
    try:
        with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
            settings = app.state.settings
            client.cookies.set(settings.auth_cookie_name, create_access_token(user.id, user.role, settings))
            yield client, jobs, user
    finally:
        app.dependency_overrides.pop(get_user_repository)
        app.dependency_overrides.pop(get_job_repository)


def job_row(user):
    now = datetime.now(UTC)
    return DebugJob(id=uuid4(), user_id=user.id, **BODY, branch="main", status=JobStatus.PENDING,
                    created_at=now, updated_at=now, cancel_requested=False, input_tokens=0, output_tokens=0)


def test_submission(api):
    client, jobs, user = api
    jobs.create.return_value = job_row(user)
    response = client.post(URL, json=BODY | {"repository_url": BODY["repository_url"] + ".git/"})
    assert response.status_code == 201 and response.json()["status"] == "PENDING"
    args = jobs.create.call_args.kwargs
    assert args["user_id"] == user.id and args["branch"] == "main"
    assert args["repository_url"] == BODY["repository_url"]
    midnight = args["submitted_at"].replace(hour=0, minute=0, second=0, microsecond=0)
    jobs.count_submissions.assert_called_once_with(user.id, midnight)
    jobs.session.get.assert_called_once_with(User, user.id, with_for_update=True, populate_existing=True)
    jobs.session.commit.assert_called_once()


@pytest.mark.parametrize("field", [
    "user_id", "status", "worker_id", "job_timeout_seconds", "final_patch", "cancel_requested",
])
def test_server_fields_rejected(api, field):
    client, jobs, _ = api
    assert client.post(URL, json=BODY | {field: "forbidden"}).status_code == 422
    jobs.create.assert_not_called()


@pytest.mark.parametrize("value", [
    "http://github.com/org/name", "https://github.com.invalid/org/name",
    "https://user@github.com/org/name", "https://github.com/org/name?key=private",
    "https://github.com/org/name#main", "https://github.com/org/name/tree/main",
    "git@github.com:org/name", "https://github.com/org/..", "https://github.com/org/.git",
    "https://github.com/org/name%2Fsecret", "https://github.com/org", "https://github.com//name",
])
def test_invalid_urls(api, value):
    client, jobs, _ = api
    response = client.post(URL, json=BODY | {"repository_url": value})
    assert response.status_code == 422 and response.json() == {"detail": "Invalid request"}
    jobs.create.assert_not_called()


@pytest.mark.parametrize("branch", ["", "-a", "HEAD", "a..b", "a//b", "a/.b", "a/", "a.lock",
                                    "a b", "a~1", "x" * 256, "x:y", "a\\b"])
def test_invalid_branches(api, branch):
    client, jobs, _ = api
    assert client.post(URL, json=BODY | {"branch": branch}).status_code == 422
    jobs.create.assert_not_called()


@pytest.mark.parametrize("issue", ["", " \n", None, "a\x00b", "x" * 5001])
def test_invalid_issue(api, issue):
    client, jobs, _ = api
    assert client.post(URL, json=BODY | {"issue_description": issue}).status_code == 422
    jobs.create.assert_not_called()


def test_configured_length_and_feature_branch(api):
    client, jobs, user = api
    app.state.settings.max_issue_description_length = 3
    assert client.post(URL, json=BODY).status_code == 422
    jobs.create.return_value = job_row(user)
    assert client.post(URL, json=BODY | {"branch": "fix/bug-1", "issue_description": "abc"}).status_code == 201
    assert jobs.create.call_args.kwargs["branch"] == "fix/bug-1"


def test_authentication_and_request_guards(api):
    client, jobs, _ = api
    assert client.post(URL, json=BODY, headers={"Origin": "https://invalid.example"}).status_code == 403
    assert client.post(URL, data=BODY).status_code == 400
    client.cookies.clear()
    assert client.post(URL, json=BODY).status_code == 401
    assert client.get(URL).status_code == client.get(f"{URL}/{uuid4()}").status_code == 401
    jobs.create.assert_not_called()


@pytest.mark.parametrize("case,status", [
    ("disabled", 401), ("quota", 429), ("active", 409), ("index", 409), ("unexpected", 500),
])
def test_submission_rolls_back(api, case, status):
    client, jobs, user = api
    if case == "disabled":
        jobs.session.get.return_value = User(id=user.id, is_active=False)
    elif case == "quota":
        jobs.count_submissions.return_value = 3
    elif case == "active":
        jobs.has_active.return_value = True
    elif case == "index":
        jobs.create.side_effect = ActiveJobError()
    else:
        jobs.create.side_effect = RuntimeError("private")
    response = client.post(URL, json=BODY)
    assert response.status_code == status and "private" not in response.text
    jobs.session.rollback.assert_called_once()
    jobs.session.commit.assert_not_called()


@pytest.mark.parametrize("current,token", [
    (UserRole.USER, UserRole.USER), (UserRole.USER, UserRole.ADMIN),
    (UserRole.ADMIN, UserRole.USER), (UserRole.ADMIN, UserRole.ADMIN),
])
def test_visibility_requires_both_roles(api, current, token):
    client, jobs, user = api
    settings = app.state.settings
    user.role = current
    client.cookies.set(settings.auth_cookie_name, create_access_token(user.id, token, settings))
    scope = None if current == token == UserRole.ADMIN else user.id
    assert client.get(URL, params={"status": "FAILED", "limit": 3, "offset": 2}).status_code == 200
    jobs.page.assert_called_once_with(owner_id=scope, status=JobStatus.FAILED, limit=3, offset=2)
    missing = uuid4()
    assert client.get(f"{URL}/{missing}").status_code == 404
    jobs.get_by_id.assert_called_once_with(missing, owner_id=scope)


def test_safe_detail_and_list(api):
    client, jobs, user = api
    job = job_row(user)
    job.status = JobStatus.FAILED
    job.worker_id = job.container_id = job.error_message = job.final_patch = "private-value"
    job.test_results = {"passed": 3, "logs": "private-value", "failed": "private-value"}
    jobs.get_by_id.return_value = job
    jobs.page.return_value = [job], 1
    detail = client.get(f"{URL}/{job.id}")
    assert detail.json()["test_results"] == {"passed": 3}
    assert detail.json()["patch_available"] is True
    assert detail.json()["error_message"] == "Job execution failed"
    page = client.get(URL)
    assert page.status_code == 200 and "issue_description" not in page.json()["items"][0]
    assert "private-value" not in page.text + detail.text


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "offset=-1", "status=unknown"])
def test_invalid_filters(api, query):
    client, jobs, _ = api
    assert client.get(f"{URL}?{query}").status_code == 422
    jobs.page.assert_not_called()


@pytest.mark.parametrize("status,code", [(JobStatus.CANCELLED, 200), (JobStatus.RUNNING, 202)])
def test_cancel_status_and_ownership(api, status, code):
    client, jobs, user = api
    job = job_row(user)
    job.status = status
    job.cancel_requested = True
    jobs.request_cancel.return_value = job
    response = client.post(f"{URL}/{job.id}/cancel")
    assert response.status_code == code and response.json()["cancel_requested"]
    assert response.json()["status"] == status.value
    jobs.request_cancel.assert_called_once_with(job.id, owner_id=user.id)
    jobs.session.commit.assert_called_once()


@pytest.mark.parametrize("visible,code", [(True, 409), (False, 404)])
def test_cancel_terminal_or_hidden(api, visible, code):
    client, jobs, user = api
    job_id = uuid4()
    jobs.request_cancel.return_value = None
    jobs.is_visible.return_value = visible
    response = client.post(f"{URL}/{job_id}/cancel")
    assert response.status_code == code
    jobs.is_visible.assert_called_once_with(job_id, owner_id=user.id)
    jobs.session.rollback.assert_called_once()
    jobs.session.commit.assert_not_called()


def test_cancel_requires_auth_and_trusted_origin(api):
    client, jobs, _ = api
    path = f"{URL}/{uuid4()}/cancel"
    assert client.post(path, headers={"Origin": "https://untrusted.example"}).status_code == 403
    assert client.post(f"{URL}/invalid/cancel").status_code == 422
    client.cookies.clear()
    assert client.post(path).status_code == 401
    jobs.request_cancel.assert_not_called()


def test_patch_download_preserves_bytes_and_uses_only_uuid_for_filename(api):
    client, jobs, user = api
    job = job_row(user)
    job.status = JobStatus.COMPLETED
    job.branch = "../../private\r\nX-Injected: unsafe"
    job.final_patch = "--- a/demo.txt\r\n+++ b/demo.txt\r\n@@ -1 +1 @@\r\n-old\r\n+caf\u00e9  \r\n"
    jobs.get_by_id.return_value = job
    path = f"{URL}/{job.id}"
    response = client.get(path + "/patch", params={"filename": "../../private"})
    jobs.get_by_id.assert_called_once_with(job.id, owner_id=user.id)
    assert response.status_code == 200 and response.content == job.final_patch.encode("utf-8")
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-disposition"] == f'attachment; filename="debugagent-{job.id}.patch"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in response.headers["cache-control"]
    assert "content-disposition" in response.headers["access-control-expose-headers"].lower()
    assert "x-injected" not in response.headers
    detail = client.get(path).json()
    assert detail["patch_available"] and "final_patch" not in detail


@pytest.mark.parametrize("patch", [None, "", " \n\t"])
def test_unavailable_patch_matches_job_detail(api, patch):
    client, jobs, user = api
    job = job_row(user)
    job.final_patch = patch
    jobs.get_by_id.return_value = job
    path = f"{URL}/{job.id}"
    assert client.get(path).json()["patch_available"] is False
    response = client.get(path + "/patch")
    assert response.status_code == 404 and response.json() == {"detail": "Patch not available"}
    assert "content-disposition" not in response.headers


def test_patch_requires_auth_and_valid_uuid(api):
    client, jobs, user = api
    assert client.get(f"{URL}/invalid/patch").status_code == 422
    assert client.get(f"{URL}/..%2Fprivate/patch").status_code == 404
    path = f"{URL}/{uuid4()}/patch"
    user.is_active = False
    assert client.get(path).status_code == 401
    client.cookies.clear()
    assert client.get(path).status_code == 401
    jobs.get_by_id.assert_not_called()


@pytest.mark.parametrize("db_role,token_role", [
    (UserRole.USER, UserRole.USER), (UserRole.USER, UserRole.ADMIN),
    (UserRole.ADMIN, UserRole.USER), (UserRole.ADMIN, UserRole.ADMIN),
])
def test_patch_uses_current_and_signed_roles(api, db_role, token_role):
    client, jobs, user = api
    user.role = db_role
    settings = app.state.settings
    client.cookies.set(settings.auth_cookie_name, create_access_token(user.id, token_role, settings))
    job_id = uuid4()
    response = client.get(f"{URL}/{job_id}/patch")
    scope = None if db_role == token_role == UserRole.ADMIN else user.id
    jobs.get_by_id.assert_called_once_with(job_id, owner_id=scope)
    assert response.status_code == 404 and response.json() == {"detail": "Job not found"}


def test_patch_openapi_describes_text_attachment(api):
    client, *_ = api
    route = client.get("/openapi.json").json()["paths"]["/api/v1/jobs/{id}/patch"]
    assert set(route) == {"get"}
    assert "text/plain" in route["get"]["responses"]["200"]["content"]


def test_swagger_job_operations(api):
    client, *_ = api
    paths = client.get("/openapi.json").json()["paths"]
    expected = {
        "": {"post": "201", "get": "200"},
        "/{id}": {"get": "200"},
        "/{id}/cancel": {"post": "200"},
        "/{id}/steps": {"get": "200"},
        "/{id}/steps/{step_id}": {"get": "200"},
        "/{id}/patch": {"get": "200"},
    }
    for suffix, methods in expected.items():
        operations = paths[URL + suffix]
        assert set(operations) == methods.keys()
        for method, success in methods.items():
            assert success in operations[method]["responses"]
    assert "202" in paths[URL + "/{id}/cancel"]["post"]["responses"]
    params = paths[URL + "/{id}/steps"]["get"]["parameters"]
    assert any(p["name"] == "after_step_index" and p["in"] == "query" for p in params)


def test_sandbox_allowlist_precedes_quota(api):
    from shared.config import ReviewedRepository

    client, jobs, user = api
    settings = app.state.settings
    settings.job_execution_mode = "sandbox"
    assert client.post(URL, json=BODY).status_code == 422
    settings.allowed_repositories = [ReviewedRepository(repository_url=BODY["repository_url"],
                                                        branch="main", commit_sha="a" * 40)]
    assert client.post(URL, json=BODY | {"branch": "other"}).status_code == 422
    jobs.count_submissions.assert_not_called()
    jobs.create.return_value = job_row(user)
    assert client.post(URL, json=BODY).status_code == 201


def test_compose_does_not_start_an_api_scheduler(monkeypatch):
    from backend import main

    scheduler = MagicMock()
    monkeypatch.setattr(main, "start_recovery", scheduler)
    with TestClient(main.compose_app()) as client:
        assert client.get("/api/v1/health").status_code == 200
    scheduler.assert_not_called()
