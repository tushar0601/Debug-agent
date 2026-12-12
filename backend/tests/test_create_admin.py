"""Bootstrap validation, hidden-input behavior and safe CLI output."""

import warnings
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from backend.app.core.validation import validate_password, validate_username
from scripts import create_admin
from shared.repositories.user_repository import DuplicateUsernameError


@pytest.mark.parametrize("password", ["abcdef", "a" * 128, "  \u03bb\u03bb  "])
def test_password_accepts_approved_bounds_without_trimming(password):
    assert validate_password(password) == password


@pytest.mark.parametrize("password", ["", "abcde", "a" * 129])
def test_password_rejects_out_of_bounds_without_echo(password):
    with pytest.raises(ValueError, match="6–128 characters"):
        validate_password(password)


@pytest.mark.parametrize("username", ["Admin", "user_1.test-name", "a" * 64])
def test_username_preserves_case(username):
    assert validate_username(username) == username


@pytest.mark.parametrize("username", ["ab", "a" * 65, " admin", "admin ", "name@site", "\u03bbuser"])
def test_invalid_username(username):
    with pytest.raises(ValueError):
        validate_username(username)


def test_password_prompt_preserves_unicode_and_confirms(monkeypatch):
    values = iter(["  \u03bb\u03bb  ", "  \u03bb\u03bb  "])
    monkeypatch.setattr(create_admin, "getpass", lambda prompt: next(values))
    assert create_admin.prompt_password() == "  \u03bb\u03bb  "


def test_mismatched_confirmation(monkeypatch):
    values = iter(["abcdef", "ghijkl"])
    monkeypatch.setattr(create_admin, "getpass", lambda prompt: next(values))
    with pytest.raises(ValueError, match="do not match"):
        create_admin.prompt_password()


def test_hidden_input_warning_aborts_before_visible_fallback(monkeypatch, capsys):
    visible_fallback = MagicMock()

    def unavailable(prompt):
        warnings.warn("Cannot hide input", create_admin.GetPassWarning)
        visible_fallback()
        return "abcdef"

    monkeypatch.setattr(create_admin, "getpass", unavailable)
    engine_factory = MagicMock()
    monkeypatch.setattr(create_admin, "create_database_engine", engine_factory)
    assert create_admin.main(["--username", "admin"]) == 1
    visible_fallback.assert_not_called()
    engine_factory.assert_not_called()
    assert "Hidden password input is unavailable" in capsys.readouterr().err


@pytest.mark.parametrize("failure", [
    DuplicateUsernameError("Username already exists"),
    create_admin.AdminAlreadyExistsError("An administrator already exists; bootstrap refused"),
    OperationalError("private-sql", {}, Exception("private-password")),
])
def test_cli_errors_are_safe_and_dispose_engine(monkeypatch, capsys, failure):
    engine = MagicMock()
    monkeypatch.setattr(create_admin, "prompt_password", lambda: "test-password")
    monkeypatch.setattr(create_admin, "create_database_engine", lambda settings: engine)
    monkeypatch.setattr(create_admin, "bootstrap_admin", MagicMock(side_effect=failure))
    assert create_admin.main(["--username", "admin"]) == 1
    output = capsys.readouterr()
    assert "created:" not in output.out
    assert "private-password" not in output.err
    assert "private-sql" not in output.err
    assert "test-password" not in output.err
    engine.dispose.assert_called_once()


def test_cli_success_prints_only_safe_fields_and_does_not_require_jwt(monkeypatch, capsys):
    monkeypatch.setenv("JWT_SECRET_KEY", "invalid-for-backend")
    engine = MagicMock()
    monkeypatch.setattr(create_admin, "prompt_password", lambda: "test-password")
    monkeypatch.setattr(create_admin, "create_database_engine", lambda settings: engine)
    user = SimpleNamespace(id=uuid4(), username="admin", daily_job_limit=7, password_hash="private-hash")
    bootstrap = MagicMock(return_value=user)
    monkeypatch.setattr(create_admin, "bootstrap_admin", bootstrap)
    assert create_admin.main(["--username", "admin", "--daily-job-limit", "7"]) == 0
    output = capsys.readouterr().out
    assert "role=ADMIN" in output and "daily_job_limit=7" in output
    assert "private-hash" not in output and "test-password" not in output
    assert bootstrap.call_args.kwargs["daily_job_limit"] == 7
    engine.dispose.assert_called_once()


def test_bootstrap_rejects_short_password_before_database_access():
    factory = MagicMock()
    with pytest.raises(ValueError, match="6–128"):
        create_admin.bootstrap_admin(factory, username="admin", password="short")
    factory.begin.assert_not_called()


def test_cli_rejects_negative_limit_before_prompt(monkeypatch):
    prompt = MagicMock()
    monkeypatch.setattr(create_admin, "prompt_password", prompt)
    with pytest.raises(SystemExit) as error:
        create_admin.main(["--username", "admin", "--daily-job-limit", "-1"])
    assert error.value.code == 2
    prompt.assert_not_called()
