"""Authentication HTTP contracts using real hashing/tokens and isolated repositories."""

from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from unittest.mock import MagicMock
from uuid import uuid4

import jwt
import pytest
from fastapi.testclient import TestClient

from backend.app.core.dependencies import get_user_repository
from backend.app.core.security import decode_access_token, hash_password
from backend.app.services import auth_service
from backend.main import app
from shared.enums import UserRole
from shared.models import User

PASSWORD = "test-pass-123"
SAFE_FIELDS = {"id", "username", "role", "is_active", "daily_job_limit", "expires_at", "created_at", "updated_at"}


@pytest.fixture(scope="module")
def stored_hash():
    return hash_password(PASSWORD)


@pytest.fixture
def account(stored_hash):
    now = datetime.now(UTC)
    return User(id=uuid4(), username="recruiter", password_hash=stored_hash, role=UserRole.USER,
                is_active=True, daily_job_limit=3, expires_at=None, created_at=now, updated_at=now)


@pytest.fixture
def repository(account):
    repo = MagicMock()
    repo.get_by_username.return_value = account
    repo.get_by_id.return_value = account
    app.dependency_overrides[get_user_repository] = lambda: repo
    try:
        yield repo
    finally:
        app.dependency_overrides.pop(get_user_repository, None)


def login(client, username="recruiter", password=PASSWORD):
    return client.post("/api/v1/auth/login", json={"username": username, "password": password})


def test_swagger_publishes_phase_two_operations():
    with TestClient(app) as client:
        docs = client.get("/docs")
        assert docs.status_code == 200 and "/openapi.json" in docs.text
        paths = client.get("/openapi.json").json()["paths"]
    for path, methods in {
        "health": {"get"}, "health/db": {"get"}, "auth/login": {"post"},
        "auth/logout": {"post"}, "auth/me": {"get"}, "users": {"get", "post"},
        "users/{id}": {"get", "patch"},
    }.items():
        assert methods <= paths[f"/api/v1/{path}"].keys()


def test_secure_cookie_is_withheld_over_http(repository, monkeypatch):
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    with TestClient(app, base_url="https://testserver", headers={"Origin": "http://localhost:8000"}) as client:
        assert login(client).status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 200
        assert client.get("http://testserver/api/v1/auth/me").status_code == 401


def test_login_me_and_logout_roundtrip(repository, account, caplog):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        response = login(client)
        assert response.status_code == 200
        assert set(response.json()) == SAFE_FIELDS
        assert response.json()["id"] == str(account.id)
        assert response.headers["cache-control"] == "no-store"
        cookie_name = app.state.settings.auth_cookie_name
        token = client.cookies[cookie_name]
        assert decode_access_token(token, app.state.settings).sub == account.id
        assert PASSWORD not in response.text and account.password_hash not in response.text
        assert token not in response.text
        current = client.get("/api/v1/auth/me")
        assert current.status_code == 200 and current.json() == response.json()
        assert current.headers["cache-control"] == "no-store"
        repository.get_by_id.assert_called_with(account.id)
        logout = client.post("/api/v1/auth/logout")
        assert logout.status_code == 204 and logout.content == b""
        assert cookie_name not in client.cookies
        assert client.get("/api/v1/auth/me").status_code == 401
        # Clearing a browser cookie does not revoke a copied token.
        client.cookies.set(cookie_name, token)
        assert client.get("/api/v1/auth/me").status_code == 200
    for secret in (PASSWORD, account.password_hash, token):
        assert secret not in caplog.text


@pytest.mark.parametrize("secure", [False, True])
def test_cookie_attributes_match_on_issue_and_delete(repository, monkeypatch, secure):
    monkeypatch.setenv("AUTH_COOKIE_SECURE", str(secure).lower())
    monkeypatch.setenv("AUTH_COOKIE_NAME", "custom_auth")
    monkeypatch.setenv("AUTH_COOKIE_PATH", "/api/v1/auth")
    with TestClient(app, headers={"Origin": "http://localhost:8000"}, base_url="https://testserver" if secure else "http://testserver") as client:
        response = login(client)
        issued = SimpleCookie(response.headers["set-cookie"])["custom_auth"]
        assert issued["httponly"] is True
        assert bool(issued["secure"]) is secure
        assert issued["samesite"] == "lax" and issued["path"] == "/api/v1/auth"
        assert issued["max-age"] == "86400" and issued["expires"]
        assert not issued["domain"]
        assert client.get("/api/v1/auth/me").status_code == 200
        deleted = SimpleCookie(client.post("/api/v1/auth/logout").headers["set-cookie"])["custom_auth"]
        for attribute in ("httponly", "secure", "samesite", "path", "domain"):
            assert deleted[attribute] == issued[attribute]
        assert deleted["max-age"] == "0"


@pytest.mark.parametrize("failure", ["unknown", "wrong_password", "inactive", "expired"])
def test_login_failures_are_indistinguishable(repository, account, failure, caplog):
    caplog.set_level("DEBUG")
    password = PASSWORD
    if failure == "unknown":
        repository.get_by_username.return_value = None
    elif failure == "wrong_password":
        password = "wrong-password"
    elif failure == "inactive":
        account.is_active = False
    else:
        account.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        response = login(client, password=password)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid credentials or account unavailable"}
    assert "set-cookie" not in response.headers
    for secret in (password, account.password_hash):
        assert secret not in caplog.text


def test_unknown_user_still_verifies_a_dummy_hash(repository, monkeypatch):
    repository.get_by_username.return_value = None
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        verify = MagicMock(return_value=False)
        monkeypatch.setattr(auth_service, "verify_password", verify)
        assert login(client).status_code == 401
        verify.assert_called_once_with(PASSWORD, auth_service.get_dummy_password_hash())


@pytest.mark.parametrize("change", ["disabled", "expired", "deleted", "role_changed"])
def test_me_uses_current_account_state(repository, account, change):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        assert login(client).status_code == 200
        if change == "disabled":
            account.is_active = False
        elif change == "expired":
            account.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "deleted":
            repository.get_by_id.return_value = None
        else:
            account.role = UserRole.ADMIN
        response = client.get("/api/v1/auth/me")
    if change == "role_changed":
        assert response.status_code == 200 and response.json()["role"] == "ADMIN"
    else:
        assert response.status_code == 401 and response.json() == {"detail": "Not authenticated"}


@pytest.mark.parametrize("kind", ["missing", "malformed", "expired", "wrong_signature"])
def test_invalid_cookies_rejected_before_account_query(repository, account, kind):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        settings = app.state.settings
        if kind == "malformed":
            client.cookies.set(settings.auth_cookie_name, "bad-cookie")
        elif kind != "missing":
            now = int(datetime.now(UTC).timestamp())
            payload = {"sub": str(account.id), "role": "USER", "iat": now - 86401,
                       "exp": now - 1 if kind == "expired" else now + 60}
            key = settings.jwt_secret_key.get_secret_value() if kind == "expired" else "wrong-test-key-" * 4
            client.cookies.set(settings.auth_cookie_name, jwt.encode(payload, key, algorithm="HS256"))
        response = client.get("/api/v1/auth/me")
        assert client.post("/api/v1/auth/logout").status_code == 204
    assert response.status_code == 401 and response.json() == {"detail": "Not authenticated"}
    repository.get_by_id.assert_not_called()


@pytest.mark.parametrize("body", [
    {"username": "recruiter", "password": "tiny"},
    {"username": "recruiter", "password": "x" * 129},
    {"username": "recruiter", "password": {"secret": "private-value"}},
    {"username": "recruiter", "password": PASSWORD, "private-value": "extra"},
    {"username": "bad username", "password": PASSWORD},
    {"username": "recruiter"},
])
def test_request_validation_never_reflects_credentials(repository, body):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        response = client.post("/api/v1/auth/login", json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid request"}
    repository.get_by_username.assert_not_called()


def test_malformed_json_is_sanitized(repository):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        response = client.post("/api/v1/auth/login", content='{"password":"private-value",',
                               headers={"Content-Type": "application/json"})
    assert response.status_code == 422 and response.json() == {"detail": "Invalid request"}


def test_request_session_closed_after_failed_login(account):
    with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
        factory = MagicMock()
        session = factory.return_value.__enter__.return_value
        session.scalar.return_value = None
        app.state.session_factory = factory
        assert login(client).status_code == 401
        factory.return_value.__exit__.assert_called_once()
