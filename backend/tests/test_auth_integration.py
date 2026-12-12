"""Cookie authentication against actual PostgreSQL, with all probe data rolled back."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from backend.app.core.security import hash_password
from backend.main import app
from shared.config import BackendSettings
from shared.database import create_database_engine, get_test_database_settings
from shared.models import User
from shared.repositories.user_repository import UserRepository

pytestmark = pytest.mark.integration


def test_cookie_authentication_observes_persisted_account_changes(monkeypatch):
    test_settings = get_test_database_settings()
    # Only the test URL is used by the app; the signing key and cookie settings
    # are synthetic and never use the user's backend signing secret.
    settings = BackendSettings(
        database_url=test_settings.database_url, jwt_secret_key="isolated-auth-test-key-" * 4,
        auth_cookie_secure=False, allowed_origins=["http://localhost:8000"], _env_file=None,
    )
    monkeypatch.setattr("backend.main.get_backend_settings", lambda: settings)
    engine = create_database_engine(test_settings, direct=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            assert connection.scalar(select(func.count()).select_from(User)) == 0, "Test users table must be empty"
            connection.rollback()
            transaction = connection.begin()
            factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
            try:
                with factory.begin() as session:
                    user = UserRepository(session).create(username="auth-probe", password_hash=hash_password("abc123"), daily_job_limit=3)
                    user_id = user.id
                with TestClient(app, headers={"Origin": "http://localhost:8000"}) as client:
                    app.state.session_factory = factory
                    response = client.post("/api/v1/auth/login", json={"username": "auth-probe", "password": "abc123"})
                    assert response.status_code == 200
                    assert "password_hash" not in response.json()
                    assert client.get("/api/v1/auth/me").json()["id"] == str(user_id)
                    with factory.begin() as session:
                        repo = UserRepository(session)
                        repo.update(repo.get_by_id(user_id), is_active=False)
                    assert client.get("/api/v1/auth/me").status_code == 401
                    assert client.post("/api/v1/auth/login", json={"username": "auth-probe", "password": "abc123"}).status_code == 401
                    with factory.begin() as session:
                        repo = UserRepository(session)
                        repo.update(repo.get_by_id(user_id), is_active=True,
                                    expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    assert client.get("/api/v1/auth/me").status_code == 401
                    assert client.post("/api/v1/auth/login", json={"username": "auth-probe", "password": "abc123"}).status_code == 401
                    with factory.begin() as session:
                        repo = UserRepository(session)
                        repo.update(repo.get_by_id(user_id), expires_at=None)
                    assert client.get("/api/v1/auth/me").status_code == 200
                    assert client.post("/api/v1/auth/logout").status_code == 204
                    assert client.get("/api/v1/auth/me").status_code == 401
            finally:
                transaction.rollback()
                assert connection.scalar(select(func.count()).select_from(User)) == 0
                connection.rollback()
    finally:
        engine.dispose()
