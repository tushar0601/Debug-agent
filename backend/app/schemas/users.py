"""Admin input contracts and paginated safe responses."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, BeforeValidator, ConfigDict,
    Field, SecretStr, StrictBool, model_validator,
)

from backend.app.core.validation import validate_password, validate_username
from backend.app.schemas.auth import UserResponse


def check_password(value: SecretStr) -> SecretStr:
    validate_password(value.get_secret_value())
    return value


def require_timestamp(value):
    if not isinstance(value, (str, datetime)):
        raise ValueError("Use an ISO timestamp with timezone")
    return value


def future_expiry(value: datetime) -> datetime:
    if value <= datetime.now(UTC):
        raise ValueError("Expiry must be in the future")
    return value


Password = Annotated[SecretStr, AfterValidator(check_password)]
Quota = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
Expiry = Annotated[AwareDatetime, BeforeValidator(require_timestamp), AfterValidator(future_expiry)]


class CreateUser(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    username: Annotated[str, AfterValidator(validate_username)]
    password: Password
    daily_job_limit: Quota = 3
    expires_at: Expiry | None = Field(
        default_factory=lambda: datetime.now(UTC) + timedelta(hours=48),
        description="Defaults to 48 hours from creation. Send null for no expiry.",
    )


class UpdateUser(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    password: Password | None = None
    is_active: StrictBool | None = None
    daily_job_limit: Quota | None = None
    expires_at: Expiry | None = None

    @model_validator(mode="after")
    def check_changes(self) -> "UpdateUser":
        if not self.model_fields_set:
            raise ValueError("Provide at least one change")
        for field in self.model_fields_set - {"expires_at"}:
            if getattr(self, field) is None:
                raise ValueError("Only expiry may be cleared")
        return self


class UserPage(BaseModel):
    items: list[UserResponse]
    total: int
    limit: int
    offset: int
