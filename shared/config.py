"""Validated configuration loaded from the repository root and environment."""

import re
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

ROOT_DIR = Path(__file__).resolve().parents[1]

GITHUB_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9](?:-?[A-Za-z0-9]){0,38})/([A-Za-z0-9_.-]{1,104})/?",
    re.IGNORECASE | re.ASCII,
)


def normalize_repository_url(value: str) -> str:
    match = GITHUB_URL.fullmatch(value)
    if not match:
        raise ValueError("Expected a GitHub HTTPS repository URL")
    owner, name = match.groups()
    if name.lower().endswith(".git"):
        name = name[:-4]
    if name in {"", ".", ".."} or len(name) > 100 or name.lower().endswith(".git"):
        raise ValueError("Invalid repository name")
    return f"https://github.com/{owner}/{name}"


def validate_branch(value: str) -> str:
    # Support literal branch names only, never ref expressions.
    if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", value)
            or value == "HEAD" or ".." in value or value.endswith(".")
            or any(not part or part.startswith(".") or part.endswith(".lock")
                   for part in value.split("/"))):
        raise ValueError("Unsupported branch name")
    return value


RepositoryURL = Annotated[str, AfterValidator(normalize_repository_url)]
BranchName = Annotated[str, Field(min_length=1, max_length=255), AfterValidator(validate_branch)]


class ReviewedRepository(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    repository_url: RepositoryURL
    branch: BranchName
    commit_sha: str = Field(pattern=r"^[0-9a-fA-F]{40}$")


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
    """Shared job policy for the API and worker."""

    job_execution_mode: Literal["simulation", "sandbox"] = "simulation"
    allowed_repositories: list[ReviewedRepository] = Field(default_factory=list)
    worker_heartbeat_interval_seconds: int = Field(default=10, gt=0)
    job_heartbeat_stale_seconds: int = Field(default=60, gt=0)

    @field_validator("allowed_repositories")
    @classmethod
    def validate_reviews(cls, entries: list[ReviewedRepository]) -> list[ReviewedRepository]:
        keys = {(entry.repository_url.lower(), entry.branch) for entry in entries}
        if len(keys) != len(entries):
            raise ValueError("ALLOWED_REPOSITORIES requires one commit per repository and branch")
        return entries

    def require_reviewed_commit(self, repository_url: str, branch: str) -> str:
        """Return the expected SHA to verify against the actual checkout before execution."""
        url = normalize_repository_url(repository_url).lower()
        for entry in self.allowed_repositories:
            if entry.repository_url.lower() == url and entry.branch == branch:
                return entry.commit_sha.lower()
        raise ValueError("Repository and branch are not approved for execution")

    @model_validator(mode="after")
    def validate_heartbeat_window(self) -> "HeartbeatSettings":
        if self.worker_heartbeat_interval_seconds >= self.job_heartbeat_stale_seconds:
            raise ValueError("WORKER_HEARTBEAT_INTERVAL_SECONDS must be less than JOB_HEARTBEAT_STALE_SECONDS")
        return self


class WorkerSettings(HeartbeatSettings):
    """Standalone worker configuration, independent of backend credentials."""

    worker_poll_interval_seconds: int = Field(default=2, gt=0)
    job_timeout_seconds: int = Field(default=300, gt=0)
    sandbox_image: str = Field(default="debugagent-sandbox:v1", pattern=r"^\S+$")
    workspace_root: str = "/tmp/debugagent"
    sandbox_memory_limit_mb: int = Field(default=512, gt=0)
    sandbox_cpu_limit: float = Field(default=1.0, gt=0, allow_inf_nan=False)
    sandbox_pids_limit: int = Field(default=64, gt=0)
    sandbox_tmpfs_limit_mb: int = Field(default=64, gt=0)
    max_repository_size_mb: int = Field(default=50, gt=0)
    max_workspace_size_mb: int = Field(default=250, gt=0)
    repository_clone_timeout_seconds: int = Field(default=60, gt=0)
    sandbox_command_timeout_seconds: int = Field(default=30, gt=0)
    max_command_output_bytes: int = Field(default=65536, gt=0)
    max_patch_size_bytes: int = Field(default=1048576, gt=0)

    @field_validator("workspace_root")
    @classmethod
    def validate_workspace_root(cls, value: str) -> str:
        # The worker runs on Linux even when settings are checked from Windows.
        path = PurePosixPath(value)
        if (not path.is_absolute() or path.anchor != "/" or len(path.parts) < 2
                or ".." in path.parts or "\\" in value or not value.isprintable()
                or value != value.strip()):
            raise ValueError("WORKSPACE_ROOT requires an absolute Linux directory below / without traversal")
        return str(path)

    @model_validator(mode="after")
    def validate_storage_limits(self) -> "WorkerSettings":
        if self.max_repository_size_mb > self.max_workspace_size_mb:
            raise ValueError("MAX_REPOSITORY_SIZE_MB cannot exceed MAX_WORKSPACE_SIZE_MB")
        return self


class WatchdogSettings(WorkerSettings):
    job_recovery_interval_seconds: int = Field(default=30, gt=0)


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
