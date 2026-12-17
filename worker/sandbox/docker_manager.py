"""One temporary sibling container per prepared job. Only reviewed Python scripts and Pytest may run."""

import logging
import re
import socket
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Thread
from time import monotonic
from uuid import UUID, uuid4

import docker
from docker.errors import DockerException, NotFound
from docker.types import Mount, Ulimit
from requests.exceptions import RequestException
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from shared.config import WorkerSettings
from shared.repositories.job_repository import JobRepository
from worker.jobs.cancellation import Deadline, JobInterrupted
from worker.sandbox.workspace_manager import (
    Workspace, WorkspaceError, WorkspaceInUse, check_runtime_storage, prepare_permissions,
)

SANDBOX_UID = 10001
logger = logging.getLogger(__name__)
DOCKER_ERRORS = (DockerException, RequestException, OSError)
JOB_LABEL = "debugagent.job_id"
ATTEMPT_LABEL = "debugagent.attempt"
MANAGED_LABEL = "debugagent.sandbox"


class SandboxError(RuntimeError):
    """Only sanitized messages may cross the worker boundary."""


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool
    duration_seconds: float = 0.0
    timed_out: bool = False
    error: str | None = None


def _repository_source(client, root: Path, job_id: UUID, job: Workspace) -> str:
    # The SDK talks to the host daemon. Worker-local paths do not identify host files.
    if (not isinstance(job_id, UUID) or not root.is_absolute() or root == root.parent
            or job.directory != root / str(job_id) or not job.repository.is_dir()
            or job.repository.resolve() != job.repository or job.repository.is_mount()
            or job.directory.is_mount()):
        raise SandboxError("Invalid job workspace")
    return str(workspace_source(client, root) / str(job_id) / "repository")


def workspace_source(client, root: Path) -> PurePosixPath | PureWindowsPath:
    """Resolve the host directory from this trusted service's actual bind mount."""
    worker = client.containers.get(socket.gethostname())
    sources = [m["Source"] for m in worker.attrs["Mounts"]
               if m["Type"] == "bind" and m["Destination"] == str(root) and m["RW"]]
    if len(sources) != 1:
        raise SandboxError("Worker workspace bind mount is unavailable")
    source = sources[0]
    base = PurePosixPath(source) if source.startswith("/") else PureWindowsPath(source)
    if not base.is_absolute() or base == base.parent or ".." in base.parts:
        raise SandboxError("Invalid workspace bind source")
    return base


class _Output:
    """Keep the bounded prefix even if Docker closes the exec stream during a kill."""

    def __init__(self, limit: int):
        self.remaining = limit
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.truncated = False

    def append(self, target: bytearray, data: bytes | None) -> None:
        if data:
            self.truncated |= len(data) > self.remaining
            target.extend(data[:self.remaining])
            self.remaining = max(0, self.remaining - len(data))

    def result(self, exit_code: int | None) -> CommandResult:
        return CommandResult(exit_code, bytes(self.stdout), bytes(self.stderr), self.truncated)


def _execute(api, container_id: str, command: list[str], output: _Output) -> int:
    exec_id = api.exec_create(container_id, command, workdir="/workspace")["Id"]
    with closing(api.exec_start(exec_id, stream=True, demux=True)) as chunks:
        for stdout, stderr in chunks:
            output.append(output.stdout, stdout)
            output.append(output.stderr, stderr)
    status = api.exec_inspect(exec_id)
    if status["Running"] or status["ExitCode"] is None:
        raise SandboxError("Sandbox command did not finish")
    return status["ExitCode"]


# Isolated Python ignores repository modules, site packages and PYTHONPATH.
_PROBE = """
import os, sys
from pathlib import Path
root = Path('/workspace')
if (Path.cwd() != root or os.getuid() == 0 or
        (root / sys.argv[1]).read_text() != sys.argv[2] or
        any(Path(p).exists() for p in ('/var/run/docker.sock', '/baseline.git', '/app/.env')) or
        {'DATABASE_URL', 'TEST_DATABASE_URL', 'JWT_SECRET_KEY', 'OPENAI_API_KEY'} & os.environ.keys()):
    sys.exit(1)
(root / sys.argv[1]).unlink()
with (root / sys.argv[1]).open('x') as marker:
    marker.write('ok')
print(sys.version.split()[0])
"""


_CALCULATOR_DEMO = r"""
from pathlib import Path
import sys
source = Path('calculator.py')
tests = Path('test_math.py')
before = b'def add(a, b):\n    return a - b\n'
if (not source.is_file() or source.is_symlink() or source.stat().st_size != len(before)
        or source.read_bytes() != before or not tests.is_file() or tests.is_symlink()
        or tests.stat().st_size > 256 or tests.read_bytes() !=
        b'from calculator import add\ndef test_add(): assert add(5, 2) == 7\n'):
    sys.exit(1)
source.write_bytes(before.replace(b'a - b', b'a + b'))
"""


def _limits(settings: WorkerSettings) -> dict:
    memory = settings.sandbox_memory_limit_mb * 1024**2
    disk = settings.max_workspace_size_mb * 1_000_000
    cpus = int(settings.sandbox_cpu_limit * 1_000_000_000)
    if cpus < 1:
        raise SandboxError("Invalid CPU limit")
    return dict(
        user=f"{SANDBOX_UID}:{SANDBOX_UID}", privileged=False,
        mem_limit=memory, memswap_limit=memory, nano_cpus=cpus,
        pids_limit=settings.sandbox_pids_limit,
        tmpfs={"/tmp": f"rw,noexec,nosuid,nodev,size={settings.sandbox_tmpfs_limit_mb}m,mode=1777"},
        ulimits=[Ulimit(name="fsize", soft=disk, hard=disk), Ulimit(name="core", soft=0, hard=0)],
    )


def _terminate(container) -> None:
    """A Docker exec has no independent kill API. Dispose of the whole PID namespace."""
    try:
        try:
            container.kill()
        except DOCKER_ERRORS:
            # The command may already have stopped the container.
            pass
        container.reload()
        if container.status not in {"dead", "exited"}:
            raise SandboxError("Sandbox termination could not be confirmed")
    except NotFound:
        return
    except DOCKER_ERRORS:
        raise SandboxError("Sandbox termination could not be confirmed") from None


@dataclass
class Sandbox:
    _container: docker.models.containers.Container = field(repr=False)
    _job: Workspace = field(repr=False)
    _settings: WorkerSettings = field(repr=False)
    _deadline: Deadline = field(repr=False)
    _closed: bool = field(default=False, init=False)
    probe: CommandResult = field(init=False, repr=False)

    @property
    def container_id(self) -> str:
        return self._container.id

    def run_python(self, script: str) -> CommandResult:
        """One literal repository-relative script, without flags or shell interpretation."""
        if (not isinstance(script, str) or len(script) > 512 or not script.endswith(".py")
                or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part)
                       for part in script.split("/"))):
            raise SandboxError("Expected a relative Python script path")
        return self._run(["python", "-B", "-u", f"/workspace/{script}"])

    def calculator_demo(self) -> CommandResult:
        # The only V1 edit. Never run a repository-provided edit script.
        return self._run(["python", "-I", "-B", "-S", "-c", _CALCULATOR_DEMO])

    def run_pytest(self) -> CommandResult:
        return self._run(["python", "-I", "-B", "-u", "-m", "pytest", "-q",
                          "-p", "no:cacheprovider", "-o", "pythonpath=.", "-o", "addopts="])

    def _run(self, command: list[str]) -> CommandResult:
        if self._closed:
            raise SandboxError("Sandbox is no longer available")
        start = monotonic()
        end = min(self._deadline.end, start + self._settings.sandbox_command_timeout_seconds)
        disk = self._settings.max_workspace_size_mb * 1_000_000
        output = _Output(self._settings.max_command_output_bytes)
        result: Future[int] = Future()

        def execute():
            try:
                code = _execute(self._container.client.api, self.container_id, command, output)
                # Only the image's idle PID 1 should survive between commands.
                if len(self._container.top(ps_args="-eo pid")["Processes"]) != 1:
                    raise SandboxError("Sandbox command left background processes")
                result.set_result(code)
            except Exception as exc:
                result.set_exception(exc)

        # The stream may block even when a command produces no output. The worker
        # retains independent control of the timer and the Docker kill request.
        thread = Thread(target=execute, daemon=True, name="sandbox-exec")
        try:
            self._deadline.check()
            check_runtime_storage(self._job, disk, end)
            if monotonic() >= end:
                raise TimeoutError
            thread.start()
            while True:
                thread.join(timeout=min(0.1, max(0, end - monotonic())))
                self._deadline.check()
                if monotonic() >= end:
                    raise TimeoutError
                finished = not thread.is_alive()
                check_runtime_storage(self._job, disk, end)
                if finished:
                    break
            response = output.result(result.result())
        except TimeoutError:
            self._abort()
            if thread.is_alive():
                thread.join(timeout=2)
            code = result.result() if result.done() and result.exception() is None else None
            response = output.result(code)
            return replace(response, duration_seconds=monotonic() - start, timed_out=True,
                           error="Sandbox command timed out")
        except (JobInterrupted, WorkspaceError, SandboxError):
            self._abort()
            raise
        except Exception:
            self._abort()
            raise SandboxError("Sandbox command failed") from None

        error = None
        if response.exit_code and any(b"ModuleNotFoundError:" in data
                                      for data in (response.stdout, response.stderr)):
            error = "A required Python module is unavailable in the sandbox"
        return replace(response, duration_seconds=monotonic() - start, error=error)

    def _abort(self) -> None:
        self._closed = True
        _terminate(self._container)


def _verify(active: Sandbox, source: str) -> None:
    container, job = active._container, active._job
    container.reload()
    mounts = container.attrs["Mounts"]
    if (container.status != "running" or len(mounts) != 1 or mounts[0]["Type"] != "bind"
            or mounts[0]["Source"] != source or mounts[0]["Destination"] != "/workspace"
            or not mounts[0]["RW"]):
        raise SandboxError("Sandbox status or mounts are incorrect")
    marker = job.repository / f".debugagent-{uuid4().hex}"
    token = uuid4().hex
    with marker.open("x", encoding="ascii") as file:
        file.write(token)
    try:
        marker.chmod(0o644)
        result = active._run(["python", "-I", "-B", "-S", "-c", _PROBE, marker.name, token])
        if result.exit_code != 0 or result.timed_out or marker.read_text(encoding="ascii") != "ok":
            raise SandboxError("Sandbox workspace verification failed")
        active.probe = result
    finally:
        marker.unlink(missing_ok=True)


def remove_container(container) -> None:
    """Remove a previously verified sandbox by immutable ID."""
    try:
        try:
            container.stop(timeout=2)
        except NotFound:
            return
        except DOCKER_ERRORS:
            logger.warning("Sandbox stop failed, forcing removal")
        container.remove(force=True, v=True)
    except NotFound:
        return
    except DOCKER_ERRORS:
        raise WorkspaceInUse("Sandbox cleanup failed") from None


def _cleanup(client, container, name: str, labels: dict[str, str]) -> None:
    try:
        if container is None:
            # The daemon may have created it even if the response was lost.
            container = client.containers.get(name)
            if any(container.labels.get(k) != v for k, v in labels.items()):
                return
        remove_container(container)
    except NotFound:
        return
    except DOCKER_ERRORS:
        logger.error("Sandbox cleanup failed for %s", name)
        raise WorkspaceInUse("Sandbox cleanup failed") from None


@contextmanager
def sandbox(factory: sessionmaker[Session], settings: WorkerSettings, job_id: UUID,
            worker_id: str, job: Workspace, *, deadline: Deadline | None = None) -> Iterator[Sandbox]:
    """Nest inside prepare_repository so the container is removed before the workspace."""
    deadline = deadline or Deadline(settings.job_timeout_seconds)
    try:
        client = docker.from_env(timeout=10)
    except DOCKER_ERRORS:
        raise SandboxError("Docker daemon unavailable") from None
    with closing(client):
        try:
            if not client.ping():
                raise SandboxError("Docker daemon unavailable")
            image = client.images.get(settings.sandbox_image)
        except NotFound:
            raise SandboxError("Sandbox image unavailable") from None
        except DOCKER_ERRORS:
            raise SandboxError("Docker daemon unavailable") from None

        try:
            source = _repository_source(client, Path(settings.workspace_root), job_id, job)
            check_runtime_storage(job, settings.max_workspace_size_mb * 1_000_000, deadline.end)
            prepare_permissions(job.repository, SANDBOX_UID)
            if deadline.expired():
                raise TimeoutError
        except TimeoutError:
            raise SandboxError("Job timed out before sandbox creation") from None
        except DOCKER_ERRORS:
            raise SandboxError("Cannot prepare worker workspace mount") from None
        name = f"debugagent-sandbox-{job_id}"
        labels = {MANAGED_LABEL: "true", JOB_LABEL: str(job_id), ATTEMPT_LABEL: uuid4().hex}
        container = None
        try:
            try:
                container = client.containers.create(
                    image.id, name=name, labels=labels, network_mode="none",
                    mounts=[Mount("/workspace", source, type="bind")],
                    working_dir="/workspace", use_config_proxy=False,
                    **_limits(settings),
                    read_only=True, cap_drop=["ALL"], security_opt=["no-new-privileges"],
                )
                with factory.begin() as session:
                    if not JobRepository(session).record_container(job_id, worker_id, container.id):
                        raise SandboxError("Job is no longer available for sandbox execution")
                deadline.check()
                container.start()
                ready = Sandbox(container, job, settings, deadline)
                _verify(ready, source)
            except SQLAlchemyError:
                raise SandboxError("Could not save sandbox ID") from None
            except DOCKER_ERRORS:
                raise SandboxError("Sandbox initialization failed") from None
            try:
                yield ready
            finally:
                ready._closed = True
        finally:
            _cleanup(client, container, name, labels)
