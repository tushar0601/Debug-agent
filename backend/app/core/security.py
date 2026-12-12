"""Password hashing and access tokens; no HTTP or database side effects."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.profiles import RFC_9106_LOW_MEMORY

from shared.config import BackendSettings
from shared.enums import UserRole

# Explicit Argon2id profile: 64 MiB, three iterations, four lanes. Each hash
# receives an independently generated salt from argon2-cffi.
_password_hasher = PasswordHasher.from_parameters(RFC_9106_LOW_MEMORY)


class InvalidAccessToken(ValueError):
    """Authentication failure without exposing token contents or library errors."""


@dataclass(frozen=True)
class AccessTokenClaims:
    sub: UUID
    role: UserRole
    iat: int
    exp: int


def hash_password(password: str) -> str:
    """Hash a password without trimming or normalizing it.

    Password policy belongs to account creation/reset validation. Never accept
    a caller-supplied salt or print plaintext/hash values.
    """
    return _password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify only stored, trusted hashes; mismatches/malformed hashes fail closed."""
    try:
        return _password_hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def create_access_token(user_id: UUID, role: UserRole, settings: BackendSettings) -> str:
    """Create a signed, not encrypted, 24-hour identity token."""
    issued_at = int(datetime.now(UTC).timestamp())
    payload = {
        "sub": str(UUID(str(user_id))),
        "role": UserRole(role).value,
        "iat": issued_at,
        "exp": issued_at + settings.jwt_access_token_expire_minutes * 60,
    }
    return jwt.encode(
        payload,
        settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )


def decode_access_token(token: str, settings: BackendSettings) -> AccessTokenClaims:
    """Verify the signature and claims before returning a typed identity.

    Current account activity, expiry and role must still be checked in the
    database by the later authentication dependencies.
    """
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "role", "iat", "exp"]},
            leeway=0,
        )
        if not isinstance(payload["sub"], str) or not isinstance(payload["role"], str):
            raise ValueError("Invalid identity claims")
        issued_at, expires_at = payload["iat"], payload["exp"]
        if type(issued_at) is not int or type(expires_at) is not int:
            raise ValueError("Timestamps must be integers")
        if issued_at < 0 or not 0 < expires_at - issued_at <= settings.jwt_access_token_expire_minutes * 60:
            raise ValueError("Invalid token lifetime")
        return AccessTokenClaims(
            sub=UUID(payload["sub"]), role=UserRole(payload["role"]),
            iat=issued_at, exp=expires_at,
        )
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
        raise InvalidAccessToken("Invalid or expired access token") from None
