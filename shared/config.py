"""Validated configuration loaded from the repository root and environment."""

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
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


class HeartbeatSettings(Settings):
    """Both processes must agree on how often a healthy worker checks in."""

    worker_heartbeat_interval_seconds: int = Field(default=10, gt=0)
    job_heartbeat_stale_seconds: int = Field(default=60, gt=0)

    @model_validator(mode="after")
    def validate_heartbeat_window(self) -> "HeartbeatSettings":
        if self.worker_heartbeat_interval_seconds >= self.job_heartbeat_stale_seconds:
            raise ValueError("WORKER_HEARTBEAT_INTERVAL_SECONDS must be less than JOB_HEARTBEAT_STALE_SECONDS")
        return self


class WorkerSettings(HeartbeatSettings):
    """Standalone worker configuration, independent of backend credentials."""

    worker_poll_interval_seconds: int = Field(default=2, gt=0)
    job_timeout_seconds: int = Field(default=300, gt=0)


def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()


class BackendSettings(HeartbeatSettings):
    """API authentication, job submission and recovery configuration."""

    max_issue_description_length: int = Field(default=5000, gt=0)
    job_recovery_interval_seconds: int = Field(default=30, gt=0)

    jwt_secret_key: SecretStr
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_access_token_expire_minutes: int = Field(default=1440, ge=1440, le=1440)
    auth_cookie_name: str = Field(
        default="debugagent_access_token",
        min_length=1,
        max_length=128,
        pattern=r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$",
    )
    auth_cookie_secure: bool = True
    login_rate_limit_max_attempts: int = Field(default=5, ge=1, le=1000)
    login_rate_limit_window_seconds: int = Field(default=60, ge=1, le=86400)
    auth_cookie_samesite: Literal["lax"] = "lax"
    auth_cookie_path: str = "/"
    allowed_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:8000", "http://127.0.0.1:8000"],
        min_length=1,
    )

    @field_validator("jwt_secret_key")
    @classmethod
    def validate_jwt_secret(cls, value: SecretStr) -> SecretStr:
        secret = value.get_secret_value()
        if len(secret.encode("utf-8")) < 32 or secret != secret.strip():
            raise ValueError("JWT_SECRET_KEY must contain at least 32 bytes with no surrounding whitespace")
        return value

    @field_validator("auth_cookie_path")
    @classmethod
    def validate_cookie_path(cls, value: str) -> str:
        if not value.startswith("/") or any(ord(c) < 32 or ord(c) >= 127 or c == ";" for c in value):
            raise ValueError("AUTH_COOKIE_PATH must be an absolute ASCII path without cookie delimiters")
        return value

    @field_validator("allowed_origins")
    @classmethod
    def validate_origins(cls, values: list[str]) -> list[str]:
        for value in values:
            try:
                origin = urlsplit(value)
                valid_port = origin.port is None or 1 <= origin.port <= 65535
            except ValueError:
                raise ValueError("ALLOWED_ORIGINS must contain valid HTTP(S) origins") from None
            if (
                origin.scheme not in {"http", "https"}
                or not origin.hostname
                or not valid_port
                or origin.username is not None
                or origin.password is not None
                or origin.path or origin.query or origin.fragment
                or "*" in value
                or any(c.isspace() or ord(c) < 32 for c in value)
            ):
                raise ValueError("ALLOWED_ORIGINS requires exact HTTP(S) origins without paths, credentials or wildcards")
            if origin.scheme == "http" and origin.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("Non-loopback ALLOWED_ORIGINS must use HTTPS")
        return values

    @model_validator(mode="after")
    def validate_cookie_security(self) -> "BackendSettings":
        if not self.auth_cookie_secure and any(
            urlsplit(origin).hostname not in {"localhost", "127.0.0.1", "::1"}
            for origin in self.allowed_origins
        ):
            raise ValueError("AUTH_COOKIE_SECURE=false is only supported with loopback development origins")
        if self.auth_cookie_name.startswith(("__Secure-", "__Host-")) and not self.auth_cookie_secure:
            raise ValueError("Prefixed authentication cookies require Secure")
        if self.auth_cookie_name.startswith("__Host-") and self.auth_cookie_path != "/":
            raise ValueError("__Host- cookies require path /")
        return self


def get_backend_settings() -> BackendSettings:
    """Validate database and API settings at startup."""
    return BackendSettings()


class IntegrationSettings(Settings):
    """Only loaded for explicitly requested database tests; never falls back."""

    database_url: SecretStr = Field(validation_alias="TEST_DATABASE_URL")
