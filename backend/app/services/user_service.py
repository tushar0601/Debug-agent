"""User management policies and transaction boundaries."""

from uuid import UUID

from backend.app.core.security import hash_password
from backend.app.schemas.auth import UserResponse
from backend.app.schemas.users import CreateUser, UpdateUser, UserPage
from shared.enums import UserRole
from shared.models import User
from shared.repositories.user_repository import UserRepository


class UserNotFoundError(Exception):
    pass


class ProtectedAdministratorError(Exception):
    pass


def get_user(repository: UserRepository, user_id: UUID) -> User:
    user = repository.get_by_id(user_id)
    if user is None:
        raise UserNotFoundError
    return user


def list_users(repository: UserRepository, limit: int, offset: int) -> UserPage:
    return UserPage(
        items=repository.list(limit=limit, offset=offset),
        total=repository.count(), limit=limit, offset=offset,
    )


def create_user(repository: UserRepository, body: CreateUser) -> UserResponse:
    # Authentication already started a transaction on this request's session.
    try:
        user = repository.create(
            username=body.username,
            password_hash=hash_password(body.password.get_secret_value()),
            daily_job_limit=body.daily_job_limit,
            expires_at=body.expires_at,
            role=UserRole.USER,
            is_active=True,
        )
        result = UserResponse.model_validate(user)
        repository.session.commit()
        return result
    except Exception:
        repository.session.rollback()
        raise


def update_user(repository: UserRepository, user_id: UUID, body: UpdateUser) -> UserResponse:
    user = get_user(repository, user_id)
    changes = body.model_dump(exclude_unset=True)
    if user.role == UserRole.ADMIN and (
        changes.get("is_active") is False or "expires_at" in changes
    ):
        raise ProtectedAdministratorError
    if "password" in changes:
        changes["password_hash"] = hash_password(changes.pop("password").get_secret_value())
    try:
        repository.update(user, **changes)
        result = UserResponse.model_validate(user)
        repository.session.commit()
        return result
    except Exception:
        repository.session.rollback()
        raise
