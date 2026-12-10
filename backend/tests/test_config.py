"""Configuration validation, secret handling, and startup behavior."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend import main
from shared.config import ROOT_DIR, Settings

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
