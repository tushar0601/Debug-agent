"""Validated configuration loaded from the repository root and environment."""

from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

ROOT_DIR = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    database_url: SecretStr

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
            valid_port = url.port is None or 1 <= url.port <= 65535
        except (ArgumentError, ValueError):
            raise ValueError("DATABASE_URL must be a valid PostgreSQL URL") from None
        if url.drivername not in {"postgresql", "postgresql+psycopg"}:
            raise ValueError("DATABASE_URL must use postgresql or postgresql+psycopg")
        if not all((url.username, url.password, url.host, url.database)) or not valid_port:
            raise ValueError("DATABASE_URL requires username, password, host, database and a valid port")
        if url.query.get("sslmode") not in {"require", "verify-ca", "verify-full"}:
            raise ValueError("DATABASE_URL must require TLS using sslmode")
        if url.query.get("channel_binding") != "require":
            raise ValueError("DATABASE_URL must set channel_binding=require")
        return value

    @property
    def sqlalchemy_url(self) -> URL:
        """Select Psycopg 3 without string replacement or credential re-encoding."""
        return make_url(self.database_url.get_secret_value()).set(drivername="postgresql+psycopg")


def get_settings() -> Settings:
    """Load settings at startup, rather than during module import."""
    return Settings()


class IntegrationSettings(Settings):
    """Only loaded for explicitly requested database tests; never falls back."""

    database_url: SecretStr = Field(validation_alias="TEST_DATABASE_URL")
