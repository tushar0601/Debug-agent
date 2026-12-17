"""Opt-in image checks using synthetic settings, with no database or queue access."""

import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = [
    pytest.mark.docker_integration,
    pytest.mark.skipif(os.getenv("RUN_DOCKER_TESTS") != "1", reason="requires built local Docker images"),
]


def docker(*args):
    return subprocess.run(
        ["docker", *args], cwd=ROOT, check=True, text=True, stdout=subprocess.PIPE, timeout=60,
    ).stdout


@pytest.fixture(scope="module")
def compose(tmp_path_factory):
    env = tmp_path_factory.mktemp("docker") / "settings.env"
    env.write_text(
        "DATABASE_URL=postgresql://user:unused@localhost/test?sslmode=require&channel_binding=require\n"
        f"JWT_SECRET_KEY={uuid4().hex}\n"
        "TEST_DATABASE_URL=must-not-be-forwarded\n"
        "WORKER_POLL_INTERVAL_SECONDS=7\n"
        "SANDBOX_IMAGE=debugagent-sandbox:v1\n",
        encoding="utf-8",
    )
    project = f"da-check-{uuid4().hex}"
    command = ["compose", "-f", "docker-compose.yml", "--env-file", str(env), "-p", project]
    with pytest.MonkeyPatch.context() as patch:
        for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
            if line and line[0].isupper() and "=" in line:
                patch.delenv(line.split("=", 1)[0], raising=False)
        try:
            yield command
        finally:
            docker(*command, "down")


def test_compose_service_boundaries(compose):
    services = json.loads(docker(*compose, "config", "--format", "json"))["services"]
    assert set(services) == {"backend", "worker", "watchdog"}
    assert "JWT_SECRET_KEY" not in services["watchdog"]["environment"]
    assert services["watchdog"]["command"] == ["python", "-m", "worker.watchdog"]
    assert "backend.main:compose_app" in services["backend"]["command"]
    assert not services["backend"].get("volumes")
    assert "JWT_SECRET_KEY" not in services["worker"]["environment"]
    for service in services.values():
        assert "TEST_DATABASE_URL" not in service["environment"]
        assert not service.get("privileged")


def test_worker_sdk_and_workspace(compose):
    docker(*compose, "run", "--rm", "--no-deps", "-T", "worker", "python", "-c", """
import docker, os, shutil, worker.main
from shared.config import get_worker_settings
from shared.models import DebugJob
from shared.repositories.job_repository import JobRepository
settings = get_worker_settings()
assert settings.worker_poll_interval_seconds == 7
assert shutil.which('git') and not os.path.exists('/app/.env')
assert os.path.ismount(settings.workspace_root)
assert os.access(settings.workspace_root, os.W_OK)
from contextlib import closing
with closing(docker.from_env()) as client:
    assert client.ping()
    assert client.images.get(settings.sandbox_image).id
    mounts = client.containers.get(os.uname().nodename).attrs['Mounts']
    sources = [m['Source'] for m in mounts
               if m['Type'] == 'bind' and m['Destination'] == settings.workspace_root]
    assert len(sources) == 1 and sources[0] != settings.workspace_root
    assert sources[0].replace(chr(92), '/').endswith('/workspaces')
""")


def test_api_image(compose):
    docker(*compose, "run", "--rm", "--no-deps", "-T", "backend", "python", "-c", """
import os, importlib.util
from backend.main import app
from shared.config import get_backend_settings
get_backend_settings()
assert '/api/v1/health' in app.openapi()['paths']
assert not os.path.exists('/var/run/docker.sock')
assert not os.path.exists('/app/.env')
assert importlib.util.find_spec('docker') is None
""")


def test_sandbox_image():
    docker("run", "--rm", "--network", "none", "debugagent-sandbox:v1", "python", "-c", """
import os, shutil, importlib.util
import fastapi, httpx, pytest, pydantic, requests
assert os.getuid() != 0 and os.getcwd() == '/workspace'
assert shutil.which('git') and not os.path.exists('/var/run/docker.sock')
assert not {'DATABASE_URL', 'JWT_SECRET_KEY', 'TEST_DATABASE_URL', 'OPENAI_API_KEY'} & os.environ.keys()
assert all(importlib.util.find_spec(name) is None for name in ('worker', 'shared', 'openai', 'docker'))
""")


def test_linux_repository_preparation():
    # No network, daemon socket, database or application secrets in this container.
    root = ROOT / "workspaces"
    root.mkdir(exist_ok=True)
    assert not root.is_symlink() and not root.is_junction()
    docker("run", "--rm", "--network", "none", "--mount", f"type=bind,src={root},dst=/jobs",
           "debugagent-worker:v1", "python", "-c", r"""
from pathlib import Path
from subprocess import check_output, Popen
from unittest.mock import patch
from uuid import uuid4
from worker.sandbox.repository_manager import _prepare, _git, PreparationError
from worker.sandbox.workspace_manager import workspace, remove_workspace, WorkspaceError
from worker.jobs.cancellation import Deadline
from shared.config import WorkerSettings

src = Path('/tmp/fixture')
src.mkdir()
def git(*args):
    return check_output(['git', *args], cwd=src).decode().strip()

git('init', '-b', 'main')
(src / 'calculator.py').write_bytes(b'def add(a,b): return a-b\n')
(src / '.gitattributes').write_text('*.py text eol=crlf\n')
def commit():
    git('add', '.')
    git('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
        'commit', '-m', 'fixture')
    return git('rev-parse', 'HEAD')

url = 'https://github.com/example/fixture'
def settings(sha):
    return WorkerSettings(_env_file=None,
        database_url='postgresql://test:unused@localhost/db?sslmode=require&channel_binding=require',
        allowed_repositories=[dict(repository_url=url, branch='main', commit_sha=sha)],
        max_repository_size_mb=1)

def transport(args, **kwargs):
    if 'clone' in args:
        assert args[-2] == url + '.git'
        assert kwargs['env']['GIT_ALLOW_PROTOCOL'] == 'https'
        assert 'http.followRedirects=false' in args and '--no-recurse-submodules' in args
        assert '--depth=1' in args and '--bare' in args and '--template=' in args
        args[-2] = src.as_uri()
        kwargs['env']['GIT_ALLOW_PROTOCOL'] = 'file'
    return Popen(args, **kwargs)

def prepare(sha, error=None):
    job_id = uuid4()
    with patch('subprocess.Popen', transport):
        try:
            with workspace(Path('/jobs'), job_id) as job:
                actual = _prepare(job, settings(sha), url, 'main', Deadline(30))
                assert error is None and actual == sha
                assert (job.repository / 'calculator.py').read_bytes() == (src / 'calculator.py').read_bytes()
                assert not (job.repository / '.git').exists()
                assert (job.baseline / 'objects').is_dir()
        except (PreparationError, WorkspaceError) as exc:
            assert error and error in str(exc), str(exc)
    assert not (Path('/jobs') / str(job_id)).exists()

sha = commit()
prepare(sha)
prepare('0'*40, 'reviewed commit')
(src / 'link').symlink_to('/etc/passwd')
prepare(commit(), 'Unsupported')
(src / 'link').unlink()
(src / 'big').write_bytes(b'x' * 1_000_001)
prepare(commit(), 'size limit')

with workspace(Path('/jobs'), uuid4()) as job:
    # A controlled sleeping child stands in for a slow Git transport.
    def slow_git(args, **kwargs):
        return Popen(['sleep', '20'], **kwargs)
    try:
        with patch('subprocess.Popen', slow_git):
            _git(job, Deadline(0.3).end, 1000000, 'clone')
    except PreparationError as exc:
        assert 'timed out' in str(exc)
    else:
        raise AssertionError('timeout missing')
    try:
        _git(job, Deadline(5).end, 1000000, 'rev-parse', '--verify', 'refs/heads/missing')
    except PreparationError as exc:
        assert 'Unable to retrieve' in str(exc)
    else:
        raise AssertionError('missing Git failure')

# A malicious replacement must never redirect cleanup outside the workspace.
outside = Path('/tmp/fixture')
root = Path('/tmp/jobs')
root.mkdir()
job_id = uuid4()
with workspace(root, job_id) as job:
    (job.repository / 'escape').symlink_to(outside, target_is_directory=True)
assert (outside / 'calculator.py').exists()
(root / str(job_id)).symlink_to(outside, target_is_directory=True)
try:
    remove_workspace(root, job_id)
except WorkspaceError:
    assert (outside / 'calculator.py').exists()
else:
    raise AssertionError('unsafe cleanup')
""")


def test_sibling_sandbox_lifecycle(compose):
    docker(*compose, "run", "--rm", "--no-deps", "-T", "worker", "python", "-c", """
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4
import docker
from shared.config import get_worker_settings
from worker.sandbox.docker_manager import JOB_LABEL, SandboxError, sandbox
from worker.sandbox.workspace_manager import workspace

settings = get_worker_settings().model_copy(update={'max_command_output_bytes': 2})
root = Path(settings.workspace_root)
factory = MagicMock()
session = factory.begin.return_value.__enter__.return_value
with closing(docker.from_env()) as client, workspace(root, uuid4()) as other:
    (other.repository / 'private').write_text('unrelated')
    for accepted in (True, False):
        job_id = uuid4()
        session.scalar.return_value = job_id if accepted else None
        with workspace(root, job_id) as job:
            job.baseline.mkdir()
            (job.repository / 'fixture.txt').write_text('reviewed')
            (job.repository / 'sitecustomize.py').write_text('raise SystemExit(5)')
            try:
                with sandbox(factory, settings, job_id, 'worker', job) as active:
                    assert accepted and active.probe.exit_code == 0
                    assert active.probe.stdout == b'3.' and active.probe.truncated and not active.probe.stderr
                    item = client.containers.get(active.container_id)
                    assert item.status == 'running' and item.labels[JOB_LABEL] == str(job_id)
                    assert item.attrs['HostConfig']['NetworkMode'] == 'none'
                    assert item.name == f'debugagent-sandbox-{job_id}'
                    assert not list(job.repository.glob('.debugagent-*'))
                    code, output = item.exec_run(['python', '-I', '-S', '-c',
                        'from pathlib import Path; print(Path("fixture.txt").read_text()); '
                        'assert not any(Path(p).exists() for p in ' +
                        repr([str(other.repository / 'private'), str(job.baseline), str(root), '/app', '/var/run/docker.sock']) + ')'])
                    assert code == 0 and output.strip() == b'reviewed'
            except SandboxError as exc:
                assert not accepted and 'no longer available' in str(exc), str(exc)
            assert not client.containers.list(all=True, filters={'label': f'{JOB_LABEL}={job_id}'})
            assert job.repository.exists()
        assert not job.directory.exists()
""")


def test_restricted_execution(compose):
    docker(*compose, "run", "--rm", "--no-deps", "-T", "worker", "python", "-c", r"""
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4
from time import sleep
import docker
from shared.config import get_worker_settings
from worker.sandbox.docker_manager import sandbox, SandboxError
from worker.sandbox.workspace_manager import workspace, WorkspaceError

settings = get_worker_settings()
root = Path(settings.workspace_root)
factory = MagicMock()
job_id = uuid4()
with closing(docker.from_env()) as client, workspace(root, job_id) as job:
    repo = job.repository
    (repo / 'data').write_text('original')
    (repo / 'probe.py').write_text('''
import errno, os, socket, sys
from pathlib import Path
assert os.getuid() == os.getgid() == 10001
assert {name for _, name in socket.if_nameindex()} == {'lo'}
status = Path('/proc/self/status').read_text().splitlines()
assert int(next(x.split()[1] for x in status if x.startswith('CapEff:')), 16) == 0
assert next(x.split()[1] for x in status if x.startswith('NoNewPrivs:')) == '1'
assert os.statvfs('/').f_flag & os.ST_RDONLY
try:
    Path('/unexpected-write').write_text('x')
except OSError as exc:
    assert exc.errno in (errno.EROFS, errno.EACCES)
else:
    raise AssertionError('writable root')
tmp = os.statvfs('/tmp')
assert tmp.f_blocks * tmp.f_frsize == 64 * 1024**2
Path('/tmp/temporary').write_text('ok')
Path('data').write_text('changed')
Path('created').write_text('new')
print('stdout')
print('stderr', file=sys.stderr)
''')
    (repo / 'test_math.py').write_text('def test_sum():\n    assert 2 + 2 == 4\n')
    (repo / 'verbose.py').write_text("import sys; print('x'*200000); print('y'*200000,file=sys.stderr)")
    (repo / 'missing.py').write_text('import nonexistent_debugagent_module')
    (repo / 'slow.py').write_text('''
import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', "import time; time.sleep(3); open('late', 'w').close()"],
                 start_new_session=True)
print('started')
time.sleep(40)
''')
    with sandbox(factory, settings, job_id, 'worker', job) as active:
        item = client.containers.get(active.container_id)
        host = item.attrs['HostConfig']
        assert host['Memory'] == host['MemorySwap'] == 512 * 1024**2
        assert host['NanoCpus'] == 1000000000 and host['PidsLimit'] == 64
        assert host['ReadonlyRootfs'] and not host['Privileged']
        assert host['NetworkMode'] == 'none' and 'ALL' in host['CapDrop']
        assert 'noexec' in host['Tmpfs']['/tmp']
        result = active.run_python('probe.py')
        assert result.exit_code == 0 and result.duration_seconds > 0, result
        assert result.stdout.strip() == b'stdout' and result.stderr.strip() == b'stderr'
        assert (repo / 'data').read_text() == 'changed' and (repo / 'created').exists()
        result = active.run_pytest()
        assert result.exit_code == 0 and b'1 passed' in result.stdout, result
        result = active.run_python('verbose.py')
        assert result.truncated and len(result.stdout) + len(result.stderr) == 65536
        result = active.run_python('missing.py')
        assert result.exit_code and 'unavailable' in result.error
        settings.sandbox_command_timeout_seconds = 1
        result = active.run_python('slow.py')
        assert result.timed_out and 0.9 <= result.duration_seconds < 10, result
        assert b'started' in result.stdout, result
        item.reload()
        assert item.status == 'exited'
        sleep(3.1)
        assert not (repo / 'late').exists()
        try:
            active.run_pytest()
        except SandboxError:
            pass
        else:
            raise AssertionError('reused a terminated container')

job_id = uuid4()
settings = get_worker_settings().model_copy(update={'max_repository_size_mb': 1, 'max_workspace_size_mb': 1})
with closing(docker.from_env()) as client, workspace(root, job_id) as job:
    (job.repository / 'fill.py').write_text('''
from pathlib import Path
import time
for name in ('a','b'):
    Path(name).write_bytes(b'x' * 600000)
time.sleep(15)
''')
    with sandbox(factory, settings, job_id, 'worker', job) as active:
        try:
            active.run_python('fill.py')
        except WorkspaceError as exc:
            assert 'size limit' in str(exc), str(exc)
        else:
            raise AssertionError('workspace overflow not stopped')
        assert client.containers.get(active.container_id).status == 'exited'
""")


def test_detached_writer_cannot_outlive_command(compose):
    docker(*compose, "run", "--rm", "--no-deps", "-T", "worker", "python", "-c", r"""
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4
from shared.config import get_worker_settings
from worker.sandbox.docker_manager import sandbox, SandboxError
from worker.sandbox.workspace_manager import workspace

settings = get_worker_settings()
job_id = uuid4()
with workspace(Path(settings.workspace_root), job_id) as job:
    (job.repository / 'background.py').write_text('''
import subprocess, sys
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, start_new_session=True)
''')
    with sandbox(MagicMock(), settings, job_id, 'worker', job) as active:
        try:
            active.run_python('background.py')
        except SandboxError as exc:
            assert 'background processes' in str(exc), str(exc)
        else:
            raise AssertionError('background writer allowed to survive')
""")


def test_protected_multifile_patch():
    from worker.tests.patch_demo import run_demo

    assert run_demo("cases", uuid4()) == b"verified"


def test_predefined_calculator_patch():
    from worker.tests.patch_demo import run_demo

    job_id = uuid4()
    sha = run_demo("baseline", job_id)
    patch = run_demo("generate", job_id, sha)
    assert run_demo("apply", job_id, patch) == sha
