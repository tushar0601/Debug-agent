"""Create the initial administrator; run with python -m scripts.create_admin."""

import argparse
import hmac
import sys
import warnings
from getpass import GetPassWarning, getpass

from argon2.exceptions import HashingError
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from backend.app.core.security import hash_password
from backend.app.core.validation import validate_password, validate_username
from shared.config import get_settings
from shared.database import create_database_engine, create_session_factory
from shared.enums import UserRole
from shared.models import User
from shared.repositories.user_repository import DuplicateUsernameError, UserRepository


class AdminAlreadyExistsError(ValueError):
    """Bootstrap never overwrites or creates a second administrator."""


def bootstrap_admin(factory: sessionmaker[Session], *, username: str,
                    password: str, daily_job_limit: int = 3) -> User:
    validate_username(username)
    validate_password(password)
    if type(daily_job_limit) is not int or daily_job_limit < 0:
        raise ValueError("Daily job limit must be a nonnegative integer")
    # No database transaction or lock is held while prompting or hashing.
    password_hash = hash_password(password)
    with factory.begin() as session:
        session.execute(text("SET LOCAL lock_timeout = '5s'"))
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext('debugagent.bootstrap_admin'))"))
        repository = UserRepository(session)
        if repository.get_by_username(username) is not None:
            raise DuplicateUsernameError("Username already exists")
        if repository.has_admin():
            raise AdminAlreadyExistsError("An administrator already exists; bootstrap refused")
        return repository.create(username=username, password_hash=password_hash,
                                 role=UserRole.ADMIN, is_active=True,
                                 daily_job_limit=daily_job_limit, expires_at=None)


def prompt_password() -> str:
    # getpass warns before falling back to visible input. Turn that warning into
    # an error so a non-interactive console never receives plaintext fallback.
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("Admin password (6–128 characters): ")
        validate_password(password)
        confirmation = getpass("Confirm admin password: ")
    if not hmac.compare_digest(password.encode("utf-8"), confirmation.encode("utf-8")):
        raise ValueError("Passwords do not match")
    return password


def nonnegative_integer(value: str) -> int:
    try:
        result = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected a nonnegative integer") from None
    if result < 0:
        raise argparse.ArgumentTypeError("Expected a nonnegative integer")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create the initial administrator using hidden password input")
    parser.add_argument("--username", required=True, type=validate_username,
                        help="3–64 ASCII letters, digits, underscores, hyphens or dots")
    parser.add_argument("--daily-job-limit", type=nonnegative_integer, default=3,
                        help="Nonnegative daily quota (default: 3); administrators do not bypass quotas")
    args = parser.parse_args(argv)
    engine = None
    try:
        settings = get_settings()  # Database only: no JWT secret required.
        password = prompt_password()
        engine = create_database_engine(settings)
        user = bootstrap_admin(create_session_factory(engine), username=args.username,
                               password=password, daily_job_limit=args.daily_job_limit)
        print(f"Administrator created: id={user.id}, username={user.username}, "
              f"role=ADMIN, active=true, expires_at=none, daily_job_limit={user.daily_job_limit}")
        return 0
    except (GetPassWarning, EOFError):
        print("Hidden password input is unavailable; use an interactive terminal.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Administrator creation cancelled.", file=sys.stderr)
    except ValidationError:
        print("Database configuration is invalid; check the local .env.", file=sys.stderr)
    except ValueError as error:
        print(str(error), file=sys.stderr)
    except (SQLAlchemyError, HashingError):
        print("Administrator creation failed; check database availability and migrations. No credentials were printed.", file=sys.stderr)
    finally:
        if engine is not None:
            engine.dispose()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
