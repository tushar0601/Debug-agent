"""Admin authorization through test-only routes; production routing is unchanged."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from uuid import uuid4

import jwt
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from backend.app.core.dependencies import get_user_repository, require_admin
from backend.app.core.security import create_access_token, hash_password
from backend.app.routes.auth import router as auth_router
from shared.config import BackendSettings
from shared.database import create_database_engine, get_test_database_settings
from shared.enums import UserRole
from shared.models import User
from shared.repositories.user_repository import UserRepository


def authorization_app(settings):
    test_app = FastAPI()
    test_app.state.settings = settings
    test_app.include_router(auth_router, prefix="/api/v1")

    @test_app.get("/test-only/admin")
    def admin_probe(user: User = Depends(require_admin)):
        return {"id": str(user.id)}

    return test_app


@pytest.fixture
def authorization_context():
    settings = BackendSettings(_env_file=None)
    user = User(id=uuid4(), username="authorization-probe", role=UserRole.ADMIN,
                is_active=True, expires_at=None)
    repository = MagicMock()
    repository.get_by_id.return_value = user
    test_app = authorization_app(settings)
    test_app.dependency_overrides[get_user_repository] = lambda: repository
    with TestClient(test_app) as client:
        yield client, settings, user, repository


@pytest.mark.parametrize("database_role,token_role,expected", [
    (UserRole.ADMIN, UserRole.ADMIN, 200),
    (UserRole.USER, UserRole.USER, 403),
    (UserRole.USER, UserRole.ADMIN, 403),
    (UserRole.ADMIN, UserRole.USER, 403),
])
def test_both_roles_required(authorization_context, database_role, token_role, expected):
    client, settings, user, repository = authorization_context
    user.role = database_role
    client.cookies.set(settings.auth_cookie_name, create_access_token(user.id, token_role, settings))
    response = client.get("/test-only/admin")
    assert response.status_code == expected
    assert response.json() == ({"id": str(user.id)} if expected == 200 else {"detail": "Administrator access required"})
    repository.get_by_id.assert_called_once_with(user.id)


@pytest.mark.parametrize("state", ["disabled", "expired", "deleted"])
def test_unavailable_administrator_returns_401(authorization_context, state):
    client, settings, user, repository = authorization_context
    client.cookies.set(settings.auth_cookie_name, create_access_token(user.id, UserRole.ADMIN, settings))
    if state == "disabled":
        user.is_active = False
    elif state == "expired":
        user.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    else:
        repository.get_by_id.return_value = None
    response = client.get("/test-only/admin")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}


@pytest.mark.parametrize("kind", ["missing", "malformed", "expired", "wrong_signature", "unsigned"])
def test_invalid_authentication_never_queries_admin_account(authorization_context, kind):
    client, settings, user, repository = authorization_context
    now = int(datetime.now(UTC).timestamp())
    if kind == "malformed":
        client.cookies.set(settings.auth_cookie_name, "invalid-cookie")
    elif kind != "missing":
        payload = {"sub": str(user.id), "role": "ADMIN", "iat": now - 60,
                   "exp": now - 1 if kind == "expired" else now + 3600}
        key = settings.jwt_secret_key.get_secret_value()
        if kind == "wrong_signature":
            key = "wrong-test-signing-key-" * 4
        token = jwt.encode(payload, key if kind != "unsigned" else "",
                           algorithm="HS256" if kind != "unsigned" else "none")
        client.cookies.set(settings.auth_cookie_name, token)
    response = client.get("/test-only/admin")
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    repository.get_by_id.assert_not_called()


def test_production_app_has_no_admin_probe_route():
    from backend.main import app
    assert "/test-only/admin" not in app.openapi()["paths"]


@pytest.mark.integration
def test_live_database_role_and_account_changes_require_fresh_authorization():
    database_settings = get_test_database_settings()
    settings = BackendSettings(
        database_url=database_settings.database_url, jwt_secret_key="authorization-test-key-" * 4,
        jwt_algorithm="HS256", jwt_access_token_expire_minutes=1440,
        auth_cookie_name="test_auth", auth_cookie_secure=False,
        auth_cookie_path="/", auth_cookie_samesite="lax",
        allowed_origins=["http://localhost:8000"], _env_file=None,
    )
    engine = create_database_engine(database_settings, direct=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            assert connection.scalar(select(func.count()).select_from(User)) == 0, "Test users table must be empty"
            connection.rollback()
            transaction = connection.begin()
            factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
            try:
                with factory.begin() as session:
                    user = UserRepository(session).create(username="admin-probe", password_hash=hash_password("abc123"),
                                                          role=UserRole.ADMIN, daily_job_limit=3)
                    user_id = user.id
                test_app = authorization_app(settings)
                test_app.state.session_factory = factory
                with TestClient(test_app) as client:
                    def login():
                        return client.post("/api/v1/auth/login", json={"username": "admin-probe", "password": "abc123"})

                    assert login().status_code == 200
                    assert client.get("/test-only/admin").status_code == 200
                    with factory.begin() as session:
                        session.get(User, user_id).role = UserRole.USER
                    assert client.get("/test-only/admin").status_code == 403
                    assert login().status_code == 200  # Issue a USER token.
                    assert client.get("/test-only/admin").status_code == 403
                    with factory.begin() as session:
                        session.get(User, user_id).role = UserRole.ADMIN
                    assert client.get("/test-only/admin").status_code == 403  # Old USER token.
                    assert login().status_code == 200
                    assert client.get("/test-only/admin").status_code == 200
                    with factory.begin() as session:
                        session.get(User, user_id).is_active = False
                    assert client.get("/test-only/admin").status_code == 401
                    with factory.begin() as session:
                        user = session.get(User, user_id)
                        user.is_active = True
                        user.expires_at = datetime.now(UTC) - timedelta(seconds=1)
                    assert client.get("/test-only/admin").status_code == 401
                    with factory.begin() as session:
                        session.get(User, user_id).expires_at = None
                    assert client.get("/test-only/admin").status_code == 200
                    with factory.begin() as session:
                        session.delete(session.get(User, user_id))
                    assert client.get("/test-only/admin").status_code == 401
            finally:
                transaction.rollback()
                assert connection.scalar(select(func.count()).select_from(User)) == 0
                connection.rollback()
    finally:
        engine.dispose()
