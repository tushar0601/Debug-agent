"""HTTP authorization, validation and safe user output."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.core.dependencies import get_user_repository
from backend.app.core.security import create_access_token, verify_password
from backend.main import app
from shared.enums import UserRole
from shared.models import User
from shared.repositories.user_repository import DuplicateUsernameError

URL = "/api/v1/users"
BODY = {"username": "sample", "password": "abc123"}


@pytest.fixture
def api():
    now = datetime.now(UTC)
    admin = User(id=uuid4(), username="owner", role=UserRole.ADMIN, is_active=True,
                 daily_job_limit=3, created_at=now, updated_at=now, password_hash="hidden")
    repo = MagicMock()
    repo.get_by_id.side_effect = lambda uid: admin if uid == admin.id else None
    repo.create.side_effect = lambda **kw: User(id=uuid4(), created_at=now, updated_at=now, **kw)
    app.dependency_overrides[get_user_repository] = lambda: repo
    try:
        with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
            settings = app.state.settings
            client.cookies.set(settings.auth_cookie_name, create_access_token(admin.id, admin.role, settings))
            yield client, repo, admin
    finally:
        app.dependency_overrides.pop(get_user_repository)


@pytest.mark.parametrize("method,detail,body", [
    ("POST", False, BODY), ("GET", False, None), ("GET", True, None),
    ("PATCH", True, {"daily_job_limit": 2}),
])
def test_all_routes_require_admin(api, method, detail, body):
    client, repo, admin = api
    path = URL + (f"/{admin.id}" if detail else "")
    client.cookies.clear()
    assert client.request(method, path, json=body).status_code == 401
    admin.role = UserRole.USER
    settings = app.state.settings
    client.cookies.set(settings.auth_cookie_name, create_access_token(admin.id, admin.role, settings))
    assert client.request(method, path, json=body).status_code == 403
    repo.session.commit.assert_not_called()


def test_creation_defaults_hash_and_safe_response(api):
    client, repo, _ = api
    before = datetime.now(UTC)
    response = client.post(URL, json=BODY)
    assert response.status_code == 201
    data = response.json()
    assert data["role"] == "USER" and data["is_active"] and data["daily_job_limit"] == 3
    expiry = datetime.fromisoformat(data["expires_at"])
    assert before <= expiry - timedelta(hours=48) <= datetime.now(UTC)
    stored = repo.create.call_args.kwargs["password_hash"]
    assert verify_password(BODY["password"], stored)
    assert "password" not in response.text and stored not in response.text
    repo.session.commit.assert_called_once()


@pytest.mark.parametrize("length,valid", [(5, False), (6, True), (128, True), (129, False)])
def test_create_and_reset_password_boundaries(api, length, valid):
    client, repo, admin = api
    password = "x" * length
    created = client.post(URL, json=BODY | {"password": password})
    reset = client.patch(f"{URL}/{admin.id}", json={"password": password})
    if valid:
        assert (created.status_code, reset.status_code) == (201, 200)
        for operation in (repo.create, repo.update):
            assert verify_password(password, operation.call_args.kwargs["password_hash"])
    else:
        assert (created.status_code, reset.status_code) == (422, 422)
        repo.create.assert_not_called()
        repo.update.assert_not_called()


def test_admin_responses_and_logs_exclude_credentials(api, caplog):
    client, repo, admin = api
    caplog.set_level("DEBUG")
    token = client.cookies[app.state.settings.auth_cookie_name]
    repo.list.return_value = [admin]
    repo.count.return_value = 1
    path = f"{URL}/{admin.id}"
    responses = [
        client.post(URL, json=BODY), client.get(URL), client.get(path),
        client.patch(path, json={"password": "reset-probe"}),
    ]
    assert [r.status_code for r in responses] == [201, 200, 200, 200]
    created_hash = repo.create.call_args.kwargs["password_hash"]
    reset_hash = repo.update.call_args.kwargs["password_hash"]
    repo.update.side_effect = RuntimeError(f"{token} {reset_hash} reset-probe")
    failure = client.patch(path, json={"password": "reset-probe"})
    assert failure.status_code == 500
    output = caplog.text + failure.text + "".join(r.text for r in responses)
    for secret in (token, admin.password_hash, BODY["password"], "reset-probe", created_hash, reset_hash):
        assert secret not in output


def test_duplicate_rolls_back(api):
    client, repo, _ = api
    repo.create.side_effect = DuplicateUsernameError("private detail")
    response = client.post(URL, json=BODY)
    assert response.status_code == 409 and response.json() == {"detail": "Username already exists"}
    repo.session.rollback.assert_called_once()
    repo.session.commit.assert_not_called()


@pytest.mark.parametrize("change", [
    {"role": "ADMIN"}, {"is_active": False}, {"password_hash": "secret"},
    {"username": "ab"}, {"password": "short"}, {"daily_job_limit": -1},
    {"daily_job_limit": True}, {"daily_job_limit": 2**31},
    {"expires_at": "2000-01-01T00:00:00Z"}, {"expires_at": "2099-01-01T00:00:00"},
])
def test_invalid_create(api, change):
    client, repo, _ = api
    response = client.post(URL, json=BODY | change)
    assert response.status_code == 422 and response.json() == {"detail": "Invalid request"}
    repo.create.assert_not_called()


@pytest.mark.parametrize("change", [
    {}, {"role": "ADMIN"}, {"username": "other"}, {"password": None},
    {"is_active": None}, {"daily_job_limit": None}, {"password": "short"},
    {"is_active": 0}, {"daily_job_limit": -1}, {"expires_at": "2000-01-01T00:00:00Z"},
])
def test_invalid_patch(api, change):
    client, repo, admin = api
    assert client.patch(f"{URL}/{admin.id}", json=change).status_code == 422
    repo.update.assert_not_called()


@pytest.mark.parametrize("change", [
    {"is_active": False, "daily_job_limit": 7}, {"expires_at": None},
    {"expires_at": "2099-01-01T00:00:00Z"},
])
def test_admin_protection_is_atomic(api, change):
    client, repo, admin = api
    assert client.patch(f"{URL}/{admin.id}", json=change).status_code == 403
    repo.update.assert_not_called()


def test_admin_can_reset_password_and_quota(api):
    client, repo, admin = api
    response = client.patch(f"{URL}/{admin.id}", json={"password": "newpass", "daily_job_limit": 0})
    assert response.status_code == 200
    changes = repo.update.call_args.kwargs
    assert set(changes) == {"password_hash", "daily_job_limit"}
    assert changes["daily_job_limit"] == 0 and verify_password("newpass", changes["password_hash"])


def test_missing_user_and_invalid_pagination(api):
    client, _, _ = api
    path = f"{URL}/{uuid4()}"
    assert client.get(path).status_code == 404
    assert client.patch(path, json={"daily_job_limit": 1}).status_code == 404
    for query in ("limit=0", "limit=101", "offset=-1"):
        assert client.get(f"{URL}?{query}").status_code == 422
