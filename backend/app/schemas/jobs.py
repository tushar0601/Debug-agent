"""Submission inputs and explicitly public job fields."""

import re
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from shared.enums import JobStatus

GITHUB_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9](?:-?[A-Za-z0-9]){0,38})/([A-Za-z0-9_.-]{1,104})/?",
    re.IGNORECASE | re.ASCII,
)


class CreateJob(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    repository_url: str = Field(description="HTTPS GitHub URL, e.g. https://github.com/owner/repo")
    branch: str = Field(default="main", min_length=1, max_length=255)
    issue_description: str = Field(min_length=1)

    @field_validator("repository_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        match = GITHUB_URL.fullmatch(value)
        if not match:
            raise ValueError("Expected a GitHub HTTPS repository URL")
        owner, name = match.groups()
        name = name.removesuffix(".git")
        if name in {"", ".", ".."} or len(name) > 100:
            raise ValueError("Invalid repository name")
        return f"https://github.com/{owner}/{name}"

    @field_validator("branch")
    @classmethod
    def validate_branch(cls, value: str) -> str:
        # Support a conservative subset of literal branch names, never ref expressions.
        if (not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", value)
                or value == "HEAD" or ".." in value or value.endswith(".")
                or any(not part or part.startswith(".") or part.endswith(".lock")
                       for part in value.split("/"))):
            raise ValueError("Unsupported branch name")
        return value

    @field_validator("issue_description")
    @classmethod
    def validate_issue(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("Invalid issue description")
        return value


class JobSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    repository_url: str
    branch: str
    status: JobStatus
    cancel_requested: bool
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class JobDetail(JobSummary):
    issue_description: str
    commit_sha: str | None
    input_tokens: int
    output_tokens: int
    final_summary: str | None
    test_results: dict[str, int] | None
    error_message: str | None
    patch_available: bool


class JobPage(BaseModel):
    items: list[JobSummary]
    total: int
    limit: int
    offset: int
