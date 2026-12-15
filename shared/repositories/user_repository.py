"""User queries and writes, reusable by the backend and bootstrap script."""

from datetime import datetime
from enum import Enum
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared.enums import UserRole
from shared.models import User


class DuplicateUsernameError(ValueError):
    """The username is already in use; the caller must roll back its transaction."""


class _Unset(Enum):
    VALUE = "unset"


class UserRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_by_id(self, user_id: UUID) -> User | None:
        return self.session.get(User, user_id)

    def get_for_update(self, user_id: UUID) -> User | None:
        return self.session.get(User, user_id, with_for_update=True, populate_existing=True)

    def get_by_username(self, username: str) -> User | None:
        return self.session.scalar(select(User).where(User.username == username))

    def has_admin(self) -> bool:
        # Inactive or expired administrators still prevent a second bootstrap.
        return bool(self.session.scalar(select(exists().where(User.role == UserRole.ADMIN))))

    def create(self, *, username: str, password_hash: str, daily_job_limit: int,
               role: UserRole = UserRole.USER, is_active: bool = True,
               expires_at: datetime | None = None) -> User:
        user = User(username=username, password_hash=password_hash, role=role,
                    is_active=is_active, daily_job_limit=daily_job_limit, expires_at=expires_at)
        self.session.add(user)
        try:
            self.session.flush()
        except IntegrityError as error:
            if (getattr(error.orig, "sqlstate", None) == "23505"
                    and getattr(getattr(error.orig, "diag", None), "constraint_name", None) == "uq_users_username"):
                raise DuplicateUsernameError("Username already exists") from None
            raise
        return user

    def count(self) -> int:
        return self.session.scalar(select(func.count()).select_from(User))

    def list(self, *, limit: int = 20, offset: int = 0) -> list[User]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Pagination limit must be between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("Pagination offset must be a nonnegative integer")
        query = select(User).order_by(User.created_at, User.id).limit(limit).offset(offset)
        return list(self.session.scalars(query))

    def update(self, user: User, *, password_hash: str | None = None,
               is_active: bool | None = None, daily_job_limit: int | None = None,
               expires_at: datetime | None | _Unset = _Unset.VALUE) -> User:
        # Omitted expiry preserves the value; explicit None removes expiry.
        # Username and role intentionally cannot be changed through this method.
        if password_hash is not None:
            user.password_hash = password_hash
        if is_active is not None:
            user.is_active = is_active
        if daily_job_limit is not None:
            user.daily_job_limit = daily_job_limit
        if expires_at is not _Unset.VALUE:
            user.expires_at = expires_at
        self.session.flush()
        return user
