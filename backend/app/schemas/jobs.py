"""Submission inputs and explicitly public job fields."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from shared.config import BranchName, RepositoryURL
from shared.enums import JobStatus


class CreateJob(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    repository_url: RepositoryURL = Field(description="HTTPS GitHub URL, e.g. https://github.com/owner/repo")
    branch: BranchName = "main"
    issue_description: str = Field(min_length=1)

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
