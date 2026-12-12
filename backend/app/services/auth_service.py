"""Credential and account-state checks without HTTP concerns."""

from datetime import UTC, datetime
from functools import lru_cache
import secrets

from backend.app.core.security import hash_password, verify_password
from shared.models import User
from shared.repositories.user_repository import UserRepository


class AuthenticationError(ValueError):
    """Generic failure; callers must not disclose which account check failed."""


@lru_cache(maxsize=1)
def get_dummy_password_hash() -> str:
    """Initialize at startup so unknown users also pay one verification cost."""
    return hash_password(secrets.token_urlsafe(32))


def account_is_available(user: User | None) -> bool:
    return user is not None and user.is_active and (
        user.expires_at is None or user.expires_at > datetime.now(UTC)
    )


def authenticate_user(repository: UserRepository, username: str, password: str) -> User:
    user = repository.get_by_username(username)
    stored_hash = user.password_hash if user is not None else get_dummy_password_hash()
    password_matches = verify_password(password, stored_hash)
    if not password_matches or not account_is_available(user):
        raise AuthenticationError("Invalid credentials or account unavailable")
    return user
