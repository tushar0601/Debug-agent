"""Opt-in repository/bootstrap checks on the separate, migrated Neon test branch."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from backend.app.core.security import hash_password, verify_password
from scripts.create_admin import AdminAlreadyExistsError, bootstrap_admin
from shared.enums import UserRole
from shared.repositories.user_repository import DuplicateUsernameError, UserRepository

pytestmark = pytest.mark.integration


def test_repository_lookup_pagination_and_partial_updates(user_factory):
    with user_factory.begin() as session:
        repo = UserRepository(session)
        expiry = datetime.now(UTC) + timedelta(days=2)
        users = [repo.create(username=name, password_hash="test-only", daily_job_limit=3, expires_at=expiry)
                 for name in ("Alice", "alice", "third")]
        assert repo.get_by_username("Alice").id != repo.get_by_username("alice").id
        assert repo.get_by_username("ALICE") is None
        assert repo.get_by_id(uuid4()) is None
        expected = [user.id for user in sorted(users, key=lambda u: (u.created_at, u.id))]
        assert [user.id for user in repo.list(limit=2)] == expected[:2]
        assert [user.id for user in repo.list(limit=2, offset=2)] == expected[2:]
        assert repo.list(offset=3) == []
        user = users[0]
        repo.update(user, daily_job_limit=0, is_active=False)
        assert user.expires_at == expiry and user.password_hash == "test-only"
        new_hash = hash_password("newpass")
        repo.update(user, password_hash=new_hash, expires_at=None)
        session.expire_all()
        retrieved = repo.get_by_id(user.id)
        assert retrieved.expires_at is None and retrieved.is_active is False
        assert retrieved.daily_job_limit == 0 and retrieved.role == UserRole.USER
        assert verify_password("newpass", retrieved.password_hash)


def test_duplicate_username_database_constraint_is_translated(user_factory):
    with user_factory.begin() as session:
        UserRepository(session).create(username="duplicate", password_hash="test-only", daily_job_limit=3)
    with pytest.raises(DuplicateUsernameError, match="Username already exists"):
        with user_factory.begin() as session:
            UserRepository(session).create(username="duplicate", password_hash="different", daily_job_limit=9)
    with user_factory() as session:
        repo = UserRepository(session)
        assert len(repo.list()) == 1
        assert repo.get_by_username("duplicate").password_hash == "test-only"


def test_repository_does_not_swallow_other_constraints_or_commit(user_factory):
    with pytest.raises(IntegrityError):
        with user_factory.begin() as session:
            UserRepository(session).create(username="invalid", password_hash="test-only", daily_job_limit=-1)
    with pytest.raises(RuntimeError):
        with user_factory.begin() as session:
            UserRepository(session).create(username="rollback", password_hash="test-only", daily_job_limit=3)
            raise RuntimeError("rollback probe")
    with user_factory() as session:
        assert UserRepository(session).list() == []


def test_bootstrap_admin_defaults_and_repeat_rejection(user_factory):
    admin = bootstrap_admin(user_factory, username="owner", password="abc123")
    with user_factory() as session:
        stored = UserRepository(session).get_by_id(admin.id)
        assert stored.role == UserRole.ADMIN and stored.is_active is True
        assert stored.expires_at is None and stored.daily_job_limit == 3
        assert stored.password_hash != "abc123"
        assert verify_password("abc123", stored.password_hash)
    with pytest.raises(DuplicateUsernameError):
        bootstrap_admin(user_factory, username="owner", password="different")
    with pytest.raises(AdminAlreadyExistsError):
        bootstrap_admin(user_factory, username="second-owner", password="different")
    with user_factory() as session:
        assert len(UserRepository(session).list()) == 1
        assert verify_password("abc123", UserRepository(session).get_by_id(admin.id).password_hash)


def test_bootstrap_rejects_existing_regular_username(user_factory):
    with user_factory.begin() as session:
        UserRepository(session).create(username="existing", password_hash="original", daily_job_limit=3)
    with pytest.raises(DuplicateUsernameError):
        bootstrap_admin(user_factory, username="existing", password="abc123")
    with user_factory() as session:
        user = UserRepository(session).get_by_username("existing")
        assert user.role == UserRole.USER and user.password_hash == "original"


def test_inactive_expired_admin_still_blocks_bootstrap(user_factory):
    with user_factory.begin() as session:
        UserRepository(session).create(username="old-owner", password_hash="original", daily_job_limit=3,
                                       role=UserRole.ADMIN, is_active=False,
                                       expires_at=datetime.now(UTC) - timedelta(days=1))
    with pytest.raises(AdminAlreadyExistsError):
        bootstrap_admin(user_factory, username="new-owner", password="abc123", daily_job_limit=7)
