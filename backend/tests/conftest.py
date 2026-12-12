"""Keep unit tests independent of local credentials and external databases."""

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from shared.database import create_database_engine, get_test_database_settings
from shared.models import User


@pytest.fixture(autouse=True)
def isolated_database_url(monkeypatch, request):
    if request.node.get_closest_marker("integration"):
        return
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://test_user:test_password@localhost/test_db"
        "?sslmode=require&channel_binding=require",
    )
    # Test-only values override any local secrets and backend configuration.
    monkeypatch.setenv("JWT_SECRET_KEY", "test-only-signing-key-never-use-in-production-0123456789abcdef")
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("LOGIN_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "1440")
    monkeypatch.setenv("AUTH_COOKIE_NAME", "debugagent_access_token")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    monkeypatch.setenv("AUTH_COOKIE_SAMESITE", "lax")
    monkeypatch.setenv("AUTH_COOKIE_PATH", "/")
    monkeypatch.setenv("ALLOWED_ORIGINS", '["http://localhost:8000","http://127.0.0.1:8000"]')


def pytest_addoption(parser):
    parser.addoption("--run-db-tests", action="store_true", default=False,
                     help="Run destructive migrations on the separate TEST_DATABASE_URL target")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-db-tests"):
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="requires --run-db-tests and a disposable test database"))


@pytest.fixture
def user_factory():
    engine = create_database_engine(get_test_database_settings(), direct=True)
    try:
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001", "Apply test migrations first"
            assert connection.scalar(select(func.count()).select_from(User)) == 0, "Test users table must be empty"
            connection.rollback()
            transaction = connection.begin()
            factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
            try:
                yield factory
            finally:
                transaction.rollback()
                assert connection.scalar(select(func.count()).select_from(User)) == 0
                connection.rollback()
    finally:
        engine.dispose()
