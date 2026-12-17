"""Configuration validation, secret handling, and startup behavior."""

import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import main
from shared.config import (
    ROOT_DIR, BackendSettings, IntegrationSettings, Settings, WorkerSettings, get_worker_settings,
)

VALID_URL = (
    "postgresql://test_user:p%40ssword@localhost/test_db"
    "?sslmode=require&channel_binding=require"
)


@pytest.mark.parametrize("value", ["", "bad-secret-url", "sqlite:///test.db",
    "postgresql://user:secret@localhost/db", VALID_URL.replace("localhost", "localhost:70000"),
    VALID_URL.replace("channel_binding=require", "channel_binding=disable"),
    VALID_URL.replace("sslmode=require", "sslmode=disable")])
def test_invalid_url_is_rejected_without_echoing_input(value):
    with pytest.raises(ValidationError) as error:
        Settings(database_url=value, _env_file=None)
    assert "input_value" not in str(error.value)
    assert "bad-secret-url" not in str(error.value)


def test_missing_url_is_rejected(monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_url_normalization_preserves_credentials_and_query():
    settings = Settings(database_url=VALID_URL, _env_file=None)
    assert settings.sqlalchemy_url.drivername == "postgresql+psycopg"
    assert settings.sqlalchemy_url.password == "p@ssword"
    assert settings.sqlalchemy_url.query["channel_binding"] == "require"
    assert "p%40ssword" not in repr(settings)
    assert "p%40ssword" not in settings.model_dump_json()
    assert Settings(database_url=VALID_URL.replace("postgresql://", "postgresql+psycopg://"),
                    _env_file=None).sqlalchemy_url == settings.sqlalchemy_url


def test_environment_overrides_dotenv(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(f'DATABASE_URL="{VALID_URL}"', encoding="utf-8")
    settings = Settings(_env_file=env_file)
    assert settings.sqlalchemy_url.username == "test_user"
    assert settings.sqlalchemy_url.password == "test_password"
    monkeypatch.delenv("DATABASE_URL")
    assert Settings(_env_file=env_file).sqlalchemy_url.password == "p@ssword"


def test_default_env_file_is_absolute_and_independent_of_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert Settings.model_config["env_file"] == ROOT_DIR / ".env"
    assert Settings.model_config["env_file"].is_absolute()


def test_invalid_configuration_prevents_startup(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "invalid-secret")
    with pytest.raises(ValidationError) as error:
        with TestClient(main.app):
            pass
    assert "invalid-secret" not in str(error.value)


def test_backend_secret_is_required_but_database_settings_do_not_need_it(monkeypatch):
    monkeypatch.delenv("JWT_SECRET_KEY")
    assert Settings(_env_file=None).sqlalchemy_url.database == "test_db"
    monkeypatch.setenv("TEST_DATABASE_URL", VALID_URL)
    assert IntegrationSettings(_env_file=None).sqlalchemy_url.database == "test_db"
    with pytest.raises(ValidationError):
        BackendSettings(_env_file=None)


def test_missing_backend_secret_prevents_startup(monkeypatch):
    monkeypatch.delenv("JWT_SECRET_KEY")
    monkeypatch.setattr(main, "get_backend_settings", lambda: BackendSettings(_env_file=None))
    with pytest.raises(ValidationError):
        with TestClient(main.app):
            pass


@pytest.mark.parametrize("secret", ["", "short-secret", " " * 64, "x" * 32 + " "])
def test_weak_or_blank_secret_is_rejected_without_echo(secret):
    with pytest.raises(ValidationError) as error:
        BackendSettings(jwt_secret_key=secret, _env_file=None)
    assert "input_value" not in str(error.value)
    assert "short-secret" not in str(error.value)


def test_backend_settings_mask_secret_and_have_secure_defaults(monkeypatch):
    for name in ("JWT_ALGORITHM", "JWT_ACCESS_TOKEN_EXPIRE_MINUTES", "AUTH_COOKIE_NAME",
                 "AUTH_COOKIE_SECURE", "AUTH_COOKIE_SAMESITE", "AUTH_COOKIE_PATH", "ALLOWED_ORIGINS"):
        monkeypatch.delenv(name)
    settings = BackendSettings(_env_file=None)
    secret = settings.jwt_secret_key.get_secret_value()
    assert secret not in repr(settings)
    assert secret not in settings.model_dump_json()
    assert settings.jwt_algorithm == "HS256"
    assert settings.jwt_access_token_expire_minutes == 1440
    assert settings.auth_cookie_secure is True
    assert settings.auth_cookie_samesite == "lax"
    assert settings.auth_cookie_path == "/"


@pytest.mark.parametrize("values", [
    {"jwt_algorithm": "none"}, {"jwt_algorithm": "HS384"},
    {"jwt_access_token_expire_minutes": 0}, {"jwt_access_token_expire_minutes": 1441},
    {"auth_cookie_name": "bad;cookie"}, {"auth_cookie_name": "bad cookie"},
    {"auth_cookie_path": "relative"}, {"auth_cookie_path": "/;Secure"},
    {"auth_cookie_samesite": "none"},
    {"allowed_origins": ["*"]}, {"allowed_origins": ["null"]},
    {"allowed_origins": []}, {"allowed_origins": ["http://example.com"]},
    {"allowed_origins": ["https://example.com/path"]},
    {"allowed_origins": ["https://user:password@example.com"]},
    {"allowed_origins": ["https://example.com:70000"]},
    {"allowed_origins": ["https://example.com?query=yes"]},
    {"allowed_origins": ["https://example.com#fragment"]},
    {"allowed_origins": ["https://*.example.com"]},
    {"allowed_origins": ["https://example.com"], "auth_cookie_secure": False},
    {"auth_cookie_name": "__Secure-auth", "auth_cookie_secure": False},
    {"auth_cookie_name": "__Host-auth", "auth_cookie_secure": True, "auth_cookie_path": "/api"},
])
def test_invalid_backend_settings_are_rejected(values):
    with pytest.raises(ValidationError):
        BackendSettings(_env_file=None, **values)


def test_local_and_production_cookie_configurations():
    local = BackendSettings(_env_file=None)
    assert local.auth_cookie_secure is False
    production = BackendSettings(
        auth_cookie_secure=True, allowed_origins=["https://debugagent.example.com"], _env_file=None,
    )
    assert production.auth_cookie_secure is True


def test_backend_environment_overrides_dotenv(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    file_secret = "file-only-test-key-" * 4
    env_file.write_text(f'JWT_SECRET_KEY="{file_secret}"\nAUTH_COOKIE_SECURE=true\n', encoding="utf-8")
    assert BackendSettings(_env_file=env_file).jwt_secret_key.get_secret_value() != file_secret
    monkeypatch.delenv("JWT_SECRET_KEY")
    assert BackendSettings(_env_file=env_file).jwt_secret_key.get_secret_value() == file_secret


JOB_DEFAULTS = {
    "sandbox_memory_limit_mb": (WorkerSettings, 512),
    "sandbox_pids_limit": (WorkerSettings, 64),
    "sandbox_tmpfs_limit_mb": (WorkerSettings, 64),
    "max_repository_size_mb": (WorkerSettings, 50),
    "max_workspace_size_mb": (WorkerSettings, 250),
    "repository_clone_timeout_seconds": (WorkerSettings, 60),
    "sandbox_command_timeout_seconds": (WorkerSettings, 30),
    "max_command_output_bytes": (WorkerSettings, 65536),
    "max_patch_size_bytes": (WorkerSettings, 1048576),
    "worker_poll_interval_seconds": (WorkerSettings, 2),
    "job_timeout_seconds": (WorkerSettings, 300),
    "worker_heartbeat_interval_seconds": (WorkerSettings, 10),
    "job_heartbeat_stale_seconds": (BackendSettings, 60),
    "job_recovery_interval_seconds": (BackendSettings, 30),
    "max_issue_description_length": (BackendSettings, 5000),
}


@pytest.mark.parametrize("field", JOB_DEFAULTS)
def test_job_setting_defaults_and_overrides(field, monkeypatch, tmp_path):
    model, default = JOB_DEFAULTS[field]
    name = field.upper()
    monkeypatch.delenv(name)
    assert getattr(model(_env_file=None), field) == default
    env_file = tmp_path / ".env"
    env_file.write_text(f"{name}={default + 1}\n", encoding="utf-8")
    assert getattr(model(_env_file=env_file), field) == default + 1
    monkeypatch.setenv(name, str(default + 2))
    assert getattr(model(_env_file=env_file), field) == default + 2


@pytest.mark.parametrize("field", JOB_DEFAULTS)
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "invalid"])
def test_job_settings_require_positive_integers(field, value, monkeypatch):
    model, _ = JOB_DEFAULTS[field]
    monkeypatch.setenv(field.upper(), value)
    with pytest.raises(ValidationError) as error:
        model(_env_file=None)
    assert error.value.errors()[0]["loc"] == (field,)


@pytest.mark.parametrize("model", [BackendSettings, WorkerSettings])
@pytest.mark.parametrize("stale", [9, 10])
def test_heartbeat_must_arrive_before_stale_threshold(model, stale):
    with pytest.raises(ValidationError, match="must be less than"):
        model(_env_file=None, job_heartbeat_stale_seconds=stale)


def test_job_configuration_is_scoped_to_each_service(monkeypatch):
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "0")
    assert not hasattr(BackendSettings(_env_file=None), "worker_poll_interval_seconds")
    monkeypatch.setenv("WORKER_POLL_INTERVAL_SECONDS", "3")
    monkeypatch.setenv("JOB_RECOVERY_INTERVAL_SECONDS", "0")
    monkeypatch.delenv("JWT_SECRET_KEY")
    worker = get_worker_settings()
    assert worker.worker_poll_interval_seconds == 3
    assert worker.sqlalchemy_url.database == "test_db"
    assert not hasattr(worker, "jwt_secret_key")
    assert not hasattr(worker, "job_recovery_interval_seconds")
    monkeypatch.setenv("JOB_HEARTBEAT_STALE_SECONDS", "0")
    monkeypatch.setenv("TEST_DATABASE_URL", VALID_URL)
    assert Settings(_env_file=None).sqlalchemy_url.database == "test_db"
    assert IntegrationSettings(_env_file=None).sqlalchemy_url.database == "test_db"


REVIEW = {"repository_url": "https://github.com/Example/Demo.git/",
          "branch": "release/v1", "commit_sha": "AB" * 20}


def test_worker_sandbox_settings(monkeypatch):
    for name in ("SANDBOX_CPU_LIMIT", "SANDBOX_IMAGE", "WORKSPACE_ROOT", "JWT_SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    worker = WorkerSettings(_env_file=None)
    assert worker.sandbox_cpu_limit == 1.0
    assert worker.sandbox_image == "debugagent-sandbox:v1"
    assert worker.workspace_root == "/tmp/debugagent"
    monkeypatch.setenv("SANDBOX_CPU_LIMIT", "0.5")
    monkeypatch.setenv("SANDBOX_IMAGE", "example:v2")
    monkeypatch.setenv("WORKSPACE_ROOT", "/srv/jobs/")
    worker = WorkerSettings(_env_file=None, job_timeout_seconds=5)
    assert worker.sandbox_cpu_limit == 0.5
    assert worker.sandbox_image == "example:v2"
    assert worker.workspace_root == "/srv/jobs"


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "inf", "-inf", "invalid"])
def test_invalid_cpu_limit_is_worker_only(value, monkeypatch):
    monkeypatch.setenv("SANDBOX_CPU_LIMIT", value)
    assert not hasattr(BackendSettings(_env_file=None), "sandbox_cpu_limit")
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None)


@pytest.mark.parametrize("path", ["", "/", "/.", "//server/jobs", "jobs", "../tmp", "/tmp/../etc",
                                  "/tmp/\x00jobs", "/tmp\\jobs", "C:\\jobs"])
def test_invalid_workspace(path):
    with pytest.raises(ValidationError, match="WORKSPACE_ROOT"):
        WorkerSettings(_env_file=None, workspace_root=path)


@pytest.mark.parametrize("values", [{"sandbox_image": ""}, {"sandbox_image": "  "},
                                    {"max_repository_size_mb": 51, "max_workspace_size_mb": 50}])
def test_invalid_sandbox_configuration(values):
    with pytest.raises(ValidationError):
        WorkerSettings(_env_file=None, **values)


@pytest.mark.parametrize("model", [BackendSettings, WorkerSettings])
def test_review_policy(model, monkeypatch, tmp_path):
    monkeypatch.delenv("ALLOWED_REPOSITORIES", raising=False)
    url = "https://github.com/example/demo"
    with pytest.raises(ValueError, match="not approved"):
        model(_env_file=None).require_reviewed_commit(url, REVIEW["branch"])
    env_file = tmp_path / ".env"
    env_file.write_text(f"ALLOWED_REPOSITORIES='{json.dumps([REVIEW])}'\n", encoding="utf-8")
    settings = model(_env_file=env_file)
    assert settings.require_reviewed_commit(url, "release/v1") == "ab" * 20
    with pytest.raises(ValueError, match="not approved"):
        settings.require_reviewed_commit(url, "Release/v1")
    with pytest.raises(ValueError, match="not approved"):
        settings.require_reviewed_commit(url + "-other", "release/v1")
    monkeypatch.setenv("ALLOWED_REPOSITORIES", "[]")
    assert model(_env_file=env_file).allowed_repositories == []


@pytest.mark.parametrize("override", [
    {"repository_url": "https://github.com/example/*"},
    {"repository_url": "https://github.com.example.org/example/demo"},
    {"repository_url": "https://secret@github.com/example/demo"},
    {"repository_url": "file:///tmp/demo"},
    {"repository_url": "https://github.com/example/demo.git.git"},
    {"branch": "main*"}, {"branch": "../bad"}, {"branch": "HEAD"},
    {"commit_sha": "abc123"}, {"commit_sha": "x" * 40}, {"unexpected": True},
])
def test_invalid_review(override, monkeypatch):
    monkeypatch.setenv("ALLOWED_REPOSITORIES", json.dumps([REVIEW | override]))
    with pytest.raises(ValidationError) as error:
        WorkerSettings(_env_file=None)
    assert "secret@" not in str(error.value)


def test_duplicate_reviews_are_ambiguous():
    other = REVIEW | {"repository_url": "https://github.com/example/demo", "commit_sha": "c" * 40}
    with pytest.raises(ValidationError, match="one commit"):
        BackendSettings(_env_file=None, allowed_repositories=[REVIEW, other])


@pytest.mark.parametrize("model", [BackendSettings, WorkerSettings])
def test_execution_mode_is_explicit(monkeypatch, model):
    monkeypatch.delenv("JOB_EXECUTION_MODE")
    assert model(_env_file=None).job_execution_mode == "simulation"
    monkeypatch.setenv("JOB_EXECUTION_MODE", "sandbox")
    assert model(_env_file=None).job_execution_mode == "sandbox"
    monkeypatch.setenv("JOB_EXECUTION_MODE", "auto")
    with pytest.raises(ValidationError):
        model(_env_file=None)
