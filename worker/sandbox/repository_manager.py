"""Prepare a pinned GitHub branch without checking out or executing repository code."""

import os
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from shared.config import WorkerSettings, normalize_repository_url, validate_branch
from shared.repositories.job_repository import JobRepository
from worker.jobs.cancellation import Deadline
from worker.sandbox.workspace_manager import Workspace, WorkspaceError, check_size, workspace


WINDOWS_DEVICES = {"CON", "NUL", "PRN", "AUX"} | {
    f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)
}


class PreparationError(RuntimeError):
    """Do not include Git output, local paths or credentials in job errors."""


class GitOutputLimit(PreparationError):
    """The caller's byte budget for a Git command was exceeded."""


def _check_time(end: float) -> None:
    if monotonic() >= end:
        raise PreparationError("Repository preparation timed out")


def _git(job: Workspace, end: float, limit: int, *args: str, batch: bytes = b"",
         scratch: Path | None = None, output_limit: int | None = None,
         interrupt: Callable[[], None] | None = None) -> Path:
    """Run in the trusted job directory, never in the writable checkout."""
    _check_time(end)
    if os.name != "posix":
        raise PreparationError("Repository preparation requires the Linux worker")
    env = {
        "PATH": os.defpath, "HOME": str(job.directory), "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https", "GIT_LFS_SKIP_SMUDGE": "1", "LC_ALL": "C",
    }
    if scratch is not None:
        # Patch generation must leave the trusted baseline objects and index unchanged.
        env.update(GIT_INDEX_FILE=str(scratch / "index"),
                   GIT_OBJECT_DIRECTORY=str(scratch / "objects"),
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=str(job.baseline / "objects"),
                   GIT_NO_REPLACE_OBJECTS="1")
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
           "-c", "http.followRedirects=false", "-c", "submodule.recurse=false",
           "-c", "fetch.fsckObjects=true", "-c", "gc.auto=0", *args]
    directory = scratch or job.directory
    output = directory / "output"

    def check_limits():
        if interrupt:
            interrupt()
        _check_time(end)
        if output_limit is not None and output.stat().st_size > output_limit:
            raise GitOutputLimit("Git output limit exceeded")
        check_size(job.directory, limit)

    with (directory / "input").open("w+b") as source, output.open("wb") as target:
        source.write(batch)
        source.seek(0)
        check_limits()
        with subprocess.Popen(cmd, cwd=job.directory, env=env, stdin=source, stdout=target,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            try:
                while proc.poll() is None:
                    check_limits()
                    try:
                        proc.wait(timeout=min(0.05, max(0, end - monotonic())))
                    except subprocess.TimeoutExpired:
                        continue
                check_limits()
                if proc.returncode:
                    raise PreparationError("Unable to retrieve the repository or branch")
            except BaseException:
                # Stop the HTTPS helper and index-pack as well as Git itself.
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                raise
    return output


def _export(job: Workspace, sha: str, deadline: Deadline, repo_limit: int, disk_limit: int) -> None:
    end = deadline.end
    # ls-tree reports expanded sizes, including multiple paths to the same blob.
    args = ("--git-dir=baseline.git",)
    listing = _git(job, end, disk_limit, *args, "ls-tree", "-rlz", sha, interrupt=deadline.check)
    available = repo_limit - check_size(job.baseline, repo_limit)
    files = []
    seen = set()
    if listing.stat().st_size > repo_limit:
        raise PreparationError("Repository tree exceeds size limit")
    for record in listing.read_bytes().split(b"\0"):
        if not record:
            continue
        _check_time(end)
        deadline.check()
        header, raw_path = record.split(b"\t", 1)
        mode, kind, oid, length = header.split()
        path = raw_path.decode("utf-8")
        parts = path.split("/")
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or len(parts) > 100 or path.casefold() in seen
                or any(part.lower() in {"", ".", "..", ".git", ".gitmodules"}
                       or part.endswith((".", " ")) or not part.isprintable()
                       or any(c in part for c in '\\:*?"<>|')
                       or part.split(".")[0].upper() in WINDOWS_DEVICES
                       for part in parts)):
            raise PreparationError("Unsupported file or path in repository")
        seen.add(path.casefold())
        size = int(length)
        available -= size
        if available < 0:
            raise PreparationError("Repository size limit exceeded")
        files.append((path, oid, size, mode))
    # Raw blobs bypass checkout hooks, filters, attributes and line-ending conversions.
    expanded = sum(f[2] for f in files)
    # Temporary batch input and output coexist with the baseline and exported files.
    if check_size(job.baseline, disk_limit) + 2 * expanded + 104 * len(files) > disk_limit:
        raise WorkspaceError("Workspace size limit exceeded")
    result = _git(job, end, disk_limit, *args, "cat-file", "--batch", interrupt=deadline.check,
                  batch=b"".join(oid + b"\n" for _, oid, _, _ in files))
    if check_size(job.directory, disk_limit) + expanded > disk_limit:
        raise WorkspaceError("Workspace size limit exceeded")
    with result.open("rb") as stream:
        for path, oid, size, mode in files:
            _check_time(end)
            deadline.check()
            if stream.readline().split() != [oid, b"blob", str(size).encode()]:
                raise PreparationError("Invalid Git object")
            data = stream.read(size)
            if len(data) != size or stream.read(1) != b"\n":
                raise PreparationError("Incomplete Git object")
            destination = job.repository / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as output:
                output.write(data)
            if mode == b"100755":
                destination.chmod(0o755)
    result.unlink()
    (job.directory / "input").unlink()
    check_size(job.directory, disk_limit)
    _check_time(end)


def _prepare(job: Workspace, settings: WorkerSettings, url: str, branch: str, deadline: Deadline,
             on_clone: Callable[[], None] | None = None) -> str:
    try:
        url = normalize_repository_url(url)
        validate_branch(branch)
        expected = settings.require_reviewed_commit(url, branch)
    except ValueError:
        raise PreparationError("Repository or branch is not approved") from None
    clone_end = min(deadline.end, monotonic() + settings.repository_clone_timeout_seconds)
    repo_limit = settings.max_repository_size_mb * 1_000_000
    disk_limit = settings.max_workspace_size_mb * 1_000_000
    try:
        _git(job, clone_end, repo_limit, "clone", "--bare", "--depth=1", "--single-branch",
             "--no-tags", "--no-recurse-submodules", "--template=", "--branch", branch,
             "--", url + ".git", "baseline.git", interrupt=deadline.check)
        ref = f"refs/heads/{branch}^{{commit}}"
        sha = _git(job, deadline.end, disk_limit, "--git-dir=baseline.git", "rev-parse",
                   "--verify", ref, interrupt=deadline.check).read_text(encoding="ascii").strip()
        if sha != expected:
            raise PreparationError("Branch no longer matches the reviewed commit")
        if on_clone:
            on_clone()
        _export(job, sha, deadline, repo_limit, disk_limit)
        return sha
    except (OSError, ValueError):
        raise PreparationError("Could not prepare repository files") from None


@contextmanager
def prepare_repository(factory: sessionmaker[Session], settings: WorkerSettings, job_id: UUID,
                       worker_id: str, deadline: Deadline,
                       on_clone: Callable[[], None] | None = None) -> Iterator[Workspace]:
    """Persist the verified baseline before yielding. No DB lock during network or disk I/O."""
    with factory.begin() as session:
        jobs = JobRepository(session)
        if not jobs.lock_owned_running(job_id, worker_id):
            raise PreparationError("Job is no longer available")
        row = jobs.get_by_id(job_id, owner_id=None)
        url, branch = row.repository_url, row.branch
    with workspace(Path(settings.workspace_root), job_id) as job:
        sha = _prepare(job, settings, url, branch, deadline, on_clone)
        with factory.begin() as session:
            if not JobRepository(session).record_commit(job_id, worker_id, sha):
                raise PreparationError("Job is no longer available")
        yield Workspace(job.directory, sha)
