"""Authentication input and safe account output."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

from backend.app.core.validation import validate_password, validate_username
from shared.enums import UserRole


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    username: str
    password: SecretStr

    @field_validator("username")
    @classmethod
    def check_username(cls, value: str) -> str:
        return validate_username(value)

    @field_validator("password")
    @classmethod
    def check_password(cls, value: SecretStr) -> SecretStr:
        validate_password(value.get_secret_value())
        return value


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    role: UserRole
    is_active: bool
    daily_job_limit: int
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime
