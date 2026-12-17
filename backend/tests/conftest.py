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
    monkeypatch.setenv("JOB_EXECUTION_MODE", "simulation")
    monkeypatch.setenv("ALLOWED_REPOSITORIES", "[]")
    monkeypatch.setenv("WORKSPACE_ROOT", "/tmp/debugagent")
    monkeypatch.setenv("SANDBOX_IMAGE", "debugagent-sandbox:v1")
    monkeypatch.setenv("SANDBOX_MEMORY_LIMIT_MB", "512")
    monkeypatch.setenv("SANDBOX_CPU_LIMIT", "1.0")
    monkeypatch.setenv("SANDBOX_PIDS_LIMIT", "64")
    monkeypatch.setenv("SANDBOX_TMPFS_LIMIT_MB", "64")
    monkeypatch.setenv("MAX_REPOSITORY_SIZE_MB", "50")
    monkeypatch.setenv("MAX_WORKSPACE_SIZE_MB", "250")
    monkeypatch.setenv("REPOSITORY_CLONE_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("SANDBOX_COMMAND_TIMEOUT_SECONDS", "30")
    monkeypatch.setenv("MAX_COMMAND_OUTPUT_BYTES", "65536")
    monkeypatch.setenv("MAX_PATCH_SIZE_BYTES", "1048576")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "2")
    monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "300")
    monkeypatch.setenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "10")
    monkeypatch.setenv("JOB_HEARTBEAT_STALE_SECONDS", "60")
    monkeypatch.setenv("JOB_RECOVERY_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("MAX_ISSUE_DESCRIPTION_LENGTH", "5000")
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
