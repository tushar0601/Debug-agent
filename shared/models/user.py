"""Invite-only accounts and their retained job history."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from shared.enums import UserRole
from shared.models.base import Base, CreatedAtMixin, IdentityMixin, UpdatedAtMixin

if TYPE_CHECKING:
    from shared.models.debug_job import DebugJob


class User(IdentityMixin, CreatedAtMixin, UpdatedAtMixin, Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("daily_job_limit >= 0", name="daily_job_limit_nonnegative"),)

    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role", validate_strings=True), server_default=text("'USER'")
    )
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    daily_job_limit: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    jobs: Mapped[list["DebugJob"]] = relationship(back_populates="user", passive_deletes="all")
