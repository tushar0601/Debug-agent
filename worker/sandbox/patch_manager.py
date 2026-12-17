"""Build a patch after sandbox removal, using only the protected Git object store."""

import hashlib
import os
import re
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from shared.config import WorkerSettings
from worker.jobs.cancellation import Deadline
from worker.sandbox.repository_manager import WINDOWS_DEVICES, GitOutputLimit, PreparationError, _git
from worker.sandbox.workspace_manager import Workspace, WorkspaceError, check_runtime_storage


class PatchError(RuntimeError):
    """Safe failure message, without repository contents or host paths."""


def _authorize(path: str, approved: set[str]) -> None:
    parts = path.lower().split("/")
    name = parts[-1]
    if (path not in approved or len(parts) > 100
            or any(not re.fullmatch(r"[a-z0-9_][a-z0-9_.-]*", part)
                   or part.endswith(".") or part in {"tests", "test", "__pycache__"}
                   or part.split(".")[0].upper() in WINDOWS_DEVICES for part in parts)
            or name.startswith("test_") or name.endswith("_test.py")
            or name in {"test.py", "tests.py", "conftest.py", "pytest.ini", "tox.ini",
                        "setup.cfg", "pyproject.toml", "sitecustomize.py", "usercustomize.py"}):
        raise PatchError("Change outside the approved source files")


def _fail_walk(error: OSError) -> None:
    raise error


def _changes(job: Workspace, baseline: dict[str, tuple[bytes, bytes]], approved: set[str],
             deadline: Deadline):
    """Read regular files via directory descriptors. Never give Git the writable worktree."""
    remaining = baseline.copy()
    for directory, dirs, names, fd in os.fwalk(job.repository, onerror=_fail_walk):
        if any(part.lower() == ".git" or os.path.islink(Path(directory) / part) for part in dirs):
            raise PatchError("Unsafe repository directory")
        for name in names:
            deadline.check()
            if deadline.expired():
                raise PatchError("Patch generation timed out")
            path = (Path(directory) / name).relative_to(job.repository).as_posix()
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                   dir_fd=fd), "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PatchError("Unsafe repository file")
                mode = b"100755" if info.st_mode & 0o111 else b"100644"
                digest = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False)
                while chunk := file.read(65536):
                    digest.update(chunk)
                original = remaining.pop(path, None)
                if original == (mode, digest.hexdigest().encode()):
                    continue
                _authorize(path, approved)
                if original and original[0] != mode:
                    raise PatchError("File permission changes are not permitted")
                file.seek(0)
                yield path, mode, file.read()
    for path in remaining:
        _authorize(path, approved)
        yield path, b"0", None


def generate_patch(job: Workspace, settings: WorkerSettings, commit_sha: str,
                   approved_paths: set[str], deadline: Deadline) -> str | None:
    """Call only after exiting sandbox(). Approval comes from the trusted worker."""
    if not re.fullmatch("[0-9a-f]{40}", commit_sha):
        raise PatchError("Invalid baseline commit")
    disk = settings.max_workspace_size_mb * 1_000_000
    try:
        check_runtime_storage(job, disk, deadline.end)
        if not job.baseline.is_dir() or not job.repository.is_dir():
            raise PatchError("Missing repository or baseline")
        with TemporaryDirectory(dir=job.directory) as temp:
            scratch = Path(temp)
            (scratch / "objects").mkdir()

            def git(*args: str, data: bytes = b"", cap: int | None = None) -> bytes:
                result = _git(job, deadline.end, disk, "--git-dir=baseline.git", *args,
                              batch=data, scratch=scratch, output_limit=cap, interrupt=deadline.check)
                return result.read_bytes()

            if git("rev-parse", "--verify", "HEAD^{commit}").strip() != commit_sha.encode():
                raise PatchError("Baseline commit mismatch")
            baseline = {}
            for entry in git("ls-tree", "-rz", commit_sha).split(b"\0"):
                if entry:
                    meta, raw_path = entry.split(b"\t", 1)
                    mode, kind, oid = meta.split()
                    if kind != b"blob" or mode not in (b"100644", b"100755"):
                        raise PatchError("Unsafe baseline entry")
                    baseline[raw_path.decode("utf-8")] = (mode, oid)

            updates = bytearray()
            for path, mode, contents in _changes(job, baseline, approved_paths, deadline):
                oid = b"0" * 40 if contents is None else git(
                    "hash-object", "-w", "--no-filters", "--stdin", data=contents).strip()
                updates.extend(mode + b" " + oid + b"\t" + path.encode() + b"\0")
            if not updates:
                return None
            git("read-tree", commit_sha)
            git("update-index", "-z", "--index-info", data=bytes(updates))
            expected = git("write-tree")
            patch = git("diff", "--cached", "--binary", "--full-index", "--no-ext-diff",
                        "--no-textconv", "--no-renames", commit_sha, "--",
                        cap=settings.max_patch_size_bytes)
            if not patch or b"\0" in patch:
                raise PatchError("Invalid patch output")
            # Verify the exact bytes against a fresh index before allowing persistence.
            (scratch / "index").unlink()
            git("read-tree", commit_sha)
            git("apply", "--cached", "--whitespace=nowarn", "-", data=patch)
            if git("write-tree") != expected:
                raise PatchError("Patch verification failed")
            return patch.decode("utf-8")
    except GitOutputLimit:
        raise PatchError("Patch size limit exceeded") from None
    except (PreparationError, WorkspaceError, OSError, ValueError):
        if deadline.expired():
            raise PatchError("Patch generation timed out") from None
        raise PatchError("Could not safely generate the patch") from None
