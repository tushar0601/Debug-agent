from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.app.core.dependencies import get_user_repository
from backend.app.core.security import hash_password
from backend.main import app
from shared.enums import UserRole
from shared.models import User

ORIGIN = "http://localhost:8000"
LOGIN = "/api/v1/auth/login"
BODY = {"username": "probe", "password": "test-only-pass"}


@pytest.fixture
def client_repo():
    repo = MagicMock()
    app.dependency_overrides[get_user_repository] = lambda: repo
    try:
        with TestClient(app) as client:
            yield client, repo
    finally:
        app.dependency_overrides.pop(get_user_repository)


@pytest.mark.parametrize("origin", [None, "null", "https://example.org", ORIGIN + ".example.org"])
@pytest.mark.parametrize("method,path", [
    ("POST", LOGIN), ("POST", "/api/v1/auth/logout"), ("POST", "/api/v1/users"),
    ("PATCH", "/api/v1/users/123"), ("PUT", "/future"), ("DELETE", "/future"),
])
def test_untrusted_writes_denied_before_handlers(client_repo, origin, method, path):
    client, repo = client_repo
    response = client.request(method, path, json=BODY, headers={"Origin": origin} if origin else {})
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers
    assert not repo.mock_calls


def test_preflight_and_read_policy(client_repo):
    client, _ = client_repo
    headers = {"Origin": ORIGIN, "Access-Control-Request-Method": "PATCH",
               "Access-Control-Request-Headers": "Content-Type, Accept"}
    response = client.options("/api/v1/users", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert response.headers["access-control-allow-credentials"] == "true"
    for invalid in ({"Origin": "https://example.org"}, {"Access-Control-Request-Method": "DELETE"},
                    {"Access-Control-Request-Headers": "X-Unapproved"}):
        assert client.options(LOGIN, headers=headers | invalid).status_code == 400
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/auth/me", headers={"Origin": ORIGIN}).headers["access-control-allow-origin"] == ORIGIN


def test_duplicate_origin_and_invalid_content_type(client_repo):
    client, repo = client_repo
    assert client.post(LOGIN, headers=[("Origin", ORIGIN), ("Origin", ORIGIN)], json=BODY).status_code == 403
    assert client.post(LOGIN, headers={"Origin": ORIGIN}, data=BODY).status_code == 400
    assert not repo.mock_calls


def test_login_policy_under_proxy_prefix():
    with TestClient(app, root_path="/service", headers={"Origin": ORIGIN}) as client:
        for _ in range(5):
            assert client.post("/service" + LOGIN, data=BODY).status_code == 400
        assert client.post("/service" + LOGIN, data=BODY).status_code == 429


def test_success_and_failure_count_before_hashing(client_repo):
    client, repo = client_repo
    now = datetime.now(UTC)
    repo.get_by_username.return_value = User(
        id=uuid4(), username="probe", password_hash=hash_password(BODY["password"]),
        role=UserRole.USER, is_active=True, created_at=now, updated_at=now, daily_job_limit=3,
    )
    headers = {"Origin": ORIGIN}
    assert client.post(LOGIN, json=BODY, headers=headers).status_code == 200
    for index in range(4):
        headers["X-Forwarded-For"] = f"192.0.2.{index}"
        assert client.post(LOGIN, json=BODY | {"password": "incorrect"}, headers=headers).status_code == 401
    response = client.post(LOGIN, json=BODY, headers=headers)
    assert response.status_code == 429 and 1 <= int(response.headers["retry-after"]) <= 60
    assert repo.get_by_username.call_count == 5
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 204


@pytest.mark.parametrize("status", [500, 503])
def test_sanitized_server_errors(client_repo, caplog, status):
    client, repo = client_repo
    error = RuntimeError("private-error-details")
    repo.get_by_username.side_effect = OperationalError("private-query", {}, error) if status == 503 else error
    response = client.post(LOGIN, json=BODY, headers={"Origin": ORIGIN})
    assert response.status_code == status
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert set(response.json()) == {"detail"}
    for secret in ("private-error-details", "private-query", BODY["password"]):
        assert secret not in response.text + caplog.text
