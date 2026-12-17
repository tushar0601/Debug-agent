"""Offline preparation checks. The real Git transport is tested inside Linux Docker."""

from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from shared.config import WorkerSettings
from worker.jobs.cancellation import Deadline
from worker.sandbox import repository_manager as manager
from worker.sandbox.workspace_manager import WorkspaceError, check_size, remove_workspace, workspace

URL = "https://github.com/example/demo"
SHA = "a" * 40


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.delenv("ALLOWED_REPOSITORIES", raising=False)
    config = WorkerSettings(
        _env_file=None,
        database_url="postgresql://user:unused@localhost/test?sslmode=require&channel_binding=require",
        allowed_repositories=[dict(repository_url=URL, branch="main", commit_sha=SHA)],
    )
    # Exercise the lifetime on Windows without translating a Linux worker path.
    return config.model_copy(update={"workspace_root": str(tmp_path.resolve())})


@pytest.mark.parametrize("url,branch", [
    ("file:///tmp/demo", "main"), ("https://github.com/other/demo", "main"),
    ("https://user@github.com/example/demo", "main"), (URL, "--upload-pack"),
    (URL, "../main"), (URL, "other"), (URL, "HEAD"),
])
def test_denied_before_git(settings, url, branch, monkeypatch):
    git = MagicMock()
    monkeypatch.setattr(manager, "_git", git)
    with pytest.raises(manager.PreparationError, match="not approved"):
        manager._prepare(None, settings, url, branch, Deadline(2))
    git.assert_not_called()


def test_no_workspace_reuse_or_escape(tmp_path):
    root = tmp_path.resolve()
    job_id = uuid4()
    with workspace(root, job_id) as job:
        with pytest.raises(WorkspaceError), workspace(root, job_id):
            pytest.fail("duplicate workspace")
        assert job.repository.is_dir()
        with pytest.raises(WorkspaceError):
            remove_workspace(root, "../outside")
        (job.repository / "file").write_bytes(b"123")
        assert check_size(job.directory, 3) == 3
        with pytest.raises(WorkspaceError, match="size limit"):
            check_size(job.directory, 2)
    assert not job.directory.exists()
    remove_workspace(root, job_id)


@pytest.mark.parametrize("owned", [True, False])
def test_commit_saved_before_handoff_and_cleanup(settings, monkeypatch, owned):
    factory = MagicMock()
    repo = MagicMock()
    repo.get_by_id.return_value.repository_url = URL
    repo.get_by_id.return_value.branch = "main"
    repo.record_commit.return_value = owned
    monkeypatch.setattr(manager, "JobRepository", lambda session: repo)
    monkeypatch.setattr(manager, "_prepare", MagicMock(return_value=SHA))
    job_id = uuid4()
    with pytest.raises(manager.PreparationError if not owned else RuntimeError,
                       match="no longer available" if not owned else "consumer stopped"):
        with manager.prepare_repository(factory, settings, job_id, "worker", Deadline(10)) as job:
            assert owned and job.repository.is_dir()
            assert factory.begin.return_value.__exit__.call_count == 2
            raise RuntimeError("consumer stopped")
    repo.record_commit.assert_called_once_with(job_id, "worker", SHA)
    assert not (Path(settings.workspace_root) / str(job_id)).exists()


def test_failed_clone_sanitized_and_cleaned(settings, monkeypatch):
    repo = MagicMock()
    repo.get_by_id.return_value.repository_url = URL
    repo.get_by_id.return_value.branch = "main"
    monkeypatch.setattr(manager, "JobRepository", lambda session: repo)
    monkeypatch.setattr(manager, "_git", MagicMock(side_effect=OSError("private path")))
    job_id = uuid4()
    with pytest.raises(manager.PreparationError, match="Could not prepare") as exc:
        with manager.prepare_repository(MagicMock(), settings, job_id, "worker", Deadline(10)):
            pytest.fail("failed clone was yielded")
    assert "private" not in str(exc.value)
    repo.record_commit.assert_not_called()
    assert not (Path(settings.workspace_root) / str(job_id)).exists()


def test_expired_deadline_never_starts_git(settings, monkeypatch):
    popen = MagicMock()
    monkeypatch.setattr(manager.subprocess, "Popen", popen)
    with pytest.raises(manager.PreparationError, match="timed out"):
        manager._prepare(None, settings, URL, "main", Deadline(0))
    popen.assert_not_called()


@pytest.mark.parametrize("path", [
    "tests/test_math.py", "lib/Tests/helper.py", "test_api.py", "math_test.py", "conftest.py",
    "pytest.ini", "pyproject.toml", ".git/config", "src/.git/hooks/post-checkout", ".github/action",
    ".gitattributes", ".env", "src/../outside.py", "src\\outside.py", "/absolute.py", "CON.txt",
    "bad\npath", "a:b", "src//test.py", "__pycache__/cache.pyc", "sitecustomize.py",
])
def test_patch_protected_paths_are_rejected_even_if_requested(path):
    from worker.sandbox.patch_manager import PatchError, _authorize

    with pytest.raises(PatchError):
        _authorize(path, {path})


def test_patch_approval_is_exact_and_case_sensitive():
    from worker.sandbox.patch_manager import PatchError, _authorize

    approved = {"src/calculator.py", "lib/__init__.py"}
    for path in approved:
        _authorize(path, approved)
    for path in ("src/Calculator.py", "src/calculator.py.bak", "lib/other.py"):
        with pytest.raises(PatchError):
            _authorize(path, approved)


@pytest.mark.parametrize("commit", ["main", "--help", "a" * 39, "Z" * 40])
def test_patch_requires_literal_baseline_sha(settings, commit):
    from worker.sandbox.patch_manager import PatchError, generate_patch

    with pytest.raises(PatchError, match="baseline commit"):
        generate_patch(None, settings, commit, {"calculator.py"}, Deadline(1))
