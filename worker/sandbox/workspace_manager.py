"""Job-private directories. Only repository/ may be mounted in a sandbox."""

import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import UUID


class WorkspaceError(RuntimeError):
    """Safe message for workspace failures."""


class WorkspaceInUse(WorkspaceError):
    """Removal of a potential sandbox writer could not be confirmed."""


@dataclass(frozen=True)
class Workspace:
    directory: Path
    commit_sha: str | None = None

    @property
    def baseline(self) -> Path:
        return self.directory / "baseline.git"

    @property
    def repository(self) -> Path:
        return self.directory / "repository"


def _job_path(root: Path, job_id: UUID) -> Path:
    if (not isinstance(job_id, UUID) or not root.is_absolute() or root == root.parent
            or ".." in root.parts or root.resolve() != root or not root.is_dir()):
        raise WorkspaceError("Invalid workspace root or job identifier")
    return root / str(job_id)


def remove_workspace(root: Path, job_id: UUID) -> None:
    """Called after all writers have stopped. Never recurse through a replaced job root."""
    path = _job_path(root, job_id)
    if path.is_symlink() or path.is_junction() or path.is_mount():
        raise WorkspaceError("Unsafe workspace directory")
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        if path.exists():
            raise WorkspaceError("Workspace cleanup failed") from None
    except OSError:
        raise WorkspaceError("Workspace cleanup failed") from None


@contextmanager
def workspace(root: Path, job_id: UUID) -> Iterator[Workspace]:
    job = Workspace(_job_path(root, job_id))
    try:
        job.directory.mkdir(mode=0o700)
    except OSError:
        # Never remove another attempt's directory on a failed exclusive create.
        raise WorkspaceError("Cannot create a fresh job workspace") from None
    cleanup = True
    try:
        job.repository.mkdir()
        yield job
    except WorkspaceInUse:
        # Leave the directory for trusted recovery if a writer might still exist.
        cleanup = False
        raise
    finally:
        if cleanup:
            remove_workspace(root, job_id)


def check_size(directory: Path, limit: int) -> int:
    """Logical bytes during trusted preparation. Git may rename temporary pack files."""
    total = 0
    pending = [directory]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode) and not entry.is_junction():
                    pending.append(entry.path)
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > limit:
                        raise WorkspaceError("Repository or workspace size limit exceeded")
                else:
                    raise WorkspaceError("Unsupported workspace entry")
    return total


def prepare_permissions(repository: Path, uid: int) -> None:
    """Hand off only the fresh export, before the sandbox exists. Never chown Git data."""
    if os.name != "posix":
        raise WorkspaceError("Workspace permissions require the Linux worker")
    def fail(error: OSError) -> None:
        raise error

    for _, _, files, descriptor in os.fwalk(repository, follow_symlinks=False, onerror=fail):
        os.fchown(descriptor, uid, uid)
        os.fchmod(descriptor, 0o755)
        for name in files:
            info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise WorkspaceError("Unsupported repository entry")
            os.chown(name, uid, uid, dir_fd=descriptor, follow_symlinks=False)
            os.chmod(name, 0o755 if info.st_mode & 0o111 else 0o644, dir_fd=descriptor)


def check_runtime_storage(job: Workspace, limit: int, end: float) -> None:
    """Scan a live tree by directory descriptor. Never descend through a replaced link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def visit(fd: int, depth: int) -> None:
        nonlocal limit
        if depth > 100:
            raise WorkspaceError("Workspace directory nesting exceeded")
        with os.scandir(fd) as entries:
            for entry in entries:
                if monotonic() >= end:
                    raise TimeoutError
                try:
                    info = entry.stat(follow_symlinks=False)
                    # Charge sparse files at logical size and account for filesystem blocks.
                    limit -= max(info.st_size, info.st_blocks * 512)
                    if limit < 0:
                        raise WorkspaceError("Workspace size limit exceeded")
                    if stat.S_ISDIR(info.st_mode):
                        child = os.open(entry.name, flags, dir_fd=fd)
                        try:
                            visit(child, depth + 1)
                        finally:
                            os.close(child)
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise WorkspaceError("Unsupported workspace entry")
                except FileNotFoundError:
                    # A short-lived file may have disappeared while the command ran.
                    continue

    root = os.open(job.directory, flags)
    try:
        visit(root, 0)
    finally:
        os.close(root)
