"""Exercise the real user routes inside a rollback-only PostgreSQL transaction."""

from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.app.core.security import verify_password
from backend.main import app
from scripts.create_admin import bootstrap_admin
from shared.config import BackendSettings
from shared.database import get_test_database_settings
from shared.repositories.user_repository import UserRepository

pytestmark = pytest.mark.integration
URL = "/api/v1/users"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
LOGOUT = "/api/v1/auth/logout"


def test_admin_user_lifecycle(user_factory, monkeypatch):
    settings = BackendSettings(
        database_url=get_test_database_settings().database_url,
        jwt_secret_key="isolated-user-api-key-" * 4, auth_cookie_secure=False,
        allowed_origins=["http://localhost:8000"], _env_file=None,
    )
    monkeypatch.setattr("backend.main.get_backend_settings", lambda: settings)
    owner_credentials = {"username": "owner", "password": "test-owner"}
    owner = bootstrap_admin(user_factory, **owner_credentials)
    headers = {"Origin": "http://localhost:8000"}
    # Share the server lifespan and limiter, keeping cookies independent.
    with TestClient(app, headers=headers) as admin, closing(TestClient(app, headers=headers)) as recruiter:
        app.state.session_factory = user_factory
        assert admin.post(LOGIN, json=owner_credentials).status_code == 200
        assert admin.get(ME).json()["id"] == str(owner.id)
        payload = {"username": "recruiter", "password": "abc123", "expires_at": None}
        created = admin.post(URL, json=payload)
        assert created.status_code == 201 and created.json()["expires_at"] is None
        path = f"{URL}/{created.json()['id']}"
        assert admin.post(URL, json=payload).status_code == 409
        assert admin.get(path).json() == created.json()
        pages = [admin.get(URL, params={"limit": 1, "offset": i}).json() for i in (0, 1)]
        assert all(page["total"] == 2 and page["limit"] == 1 for page in pages)
        assert {page["items"][0]["username"] for page in pages} == {"owner", "recruiter"}
        assert "password" not in str(pages)
        assert admin.patch(f"{URL}/{owner.id}", json={"is_active": False}).status_code == 403
        credentials = {"username": "recruiter", "password": "abc123"}
        assert recruiter.post(LOGIN, json=credentials).status_code == 200
        assert recruiter.get(ME).json() == created.json()
        assert recruiter.post(URL, json=payload | {"username": "other"}).status_code == 403
        assert recruiter.get(URL).status_code == 403
        assert recruiter.get(path).status_code == 403
        assert recruiter.patch(path, json={"daily_job_limit": 99}).status_code == 403
        assert admin.get(URL).json()["total"] == 2
        assert admin.get(path).json() == created.json()
        future = (datetime.now(UTC) + timedelta(days=3)).isoformat()
        updated = admin.patch(path, json={"expires_at": future, "daily_job_limit": 0, "password": "newpass"})
        assert updated.status_code == 200 and updated.json()["daily_job_limit"] == 0
        assert "password" not in updated.text and "newpass" not in updated.text
        with user_factory() as session:
            user = UserRepository(session).get_by_username("recruiter")
            assert verify_password("newpass", user.password_hash)
            assert not verify_password(credentials["password"], user.password_hash)
            assert user.daily_job_limit == 0
            assert user.expires_at == datetime.fromisoformat(future)
        assert recruiter.post(LOGOUT).status_code == 204
        assert recruiter.get(ME).status_code == 401
        assert recruiter.post(LOGIN, json=credentials).status_code == 401
        assert recruiter.post(LOGIN, json=credentials | {"password": "newpass"}).status_code == 200
        disabled = admin.patch(path, json={"is_active": False})
        assert disabled.status_code == 200 and disabled.json()["expires_at"] is not None
        assert recruiter.get(ME).status_code == 401
        assert recruiter.get(URL).status_code == 401
        enabled = admin.patch(path, json={"is_active": True, "expires_at": None})
        assert enabled.json()["expires_at"] is None and enabled.json()["is_active"]
        assert recruiter.get(ME).status_code == 200
        assert admin.post(LOGOUT).status_code == 204
        assert admin.get(ME).status_code == 401
        assert admin.get(URL).status_code == 401
