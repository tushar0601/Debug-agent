"""Temporary, deterministic calculator fixture for Docker and API integration tests."""

import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID


def run_demo(mode: str, job_id: UUID, data: bytes = b"") -> bytes:
    """Host test driver. Only the trusted worker creating a sibling receives the socket."""
    root = Path(__file__).resolve().parents[2] / "workspaces"
    root.mkdir(exist_ok=True)
    assert not root.is_symlink() and not root.is_junction()
    args = ["docker", "run", "--rm", "-i"]
    if mode not in {"queue", "recover"}:
        args += ["--network", "none"]
    if mode in {"generate", "queue", "orphan", "recover"}:
        args += ["--mount", f"type=bind,src={root},dst=/jobs",
                 "--mount", "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock"]
    args += ["debugagent-worker:v1", "python", "-c", Path(__file__).read_text(encoding="utf-8"),
             mode, str(job_id)]
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, check=True, timeout=90).stdout


def fixture(mode, job_id):
    from unittest.mock import MagicMock, patch

    from shared.config import WorkerSettings
    from worker.jobs.cancellation import Deadline
    from worker.sandbox.docker_manager import sandbox
    from worker.sandbox.patch_manager import PatchError, generate_patch
    from worker.sandbox.repository_manager import _prepare
    from worker.sandbox.workspace_manager import workspace

    source = Path("/tmp/calculator")
    source.mkdir()
    before = b"def add(a, b):\n    return a - b\n"
    after = before.replace(b"a - b", b"a + b")
    (source / "calculator.py").write_bytes(before)
    (source / "test_math.py").write_text("from calculator import add\ndef test_add(): assert add(5, 2) == 7\n")
    (source / "demo_edit.py").write_text(
        "from pathlib import Path\np = Path('calculator.py')\n"
        "p.write_bytes(p.read_bytes().replace(b'a - b', b'a + b'))\n")
    (source / "obsolete.py").write_text("old = True\n")

    def git(*args, data=b""):
        return subprocess.check_output(["git", *args], cwd=source, input=data)

    os.environ["GIT_AUTHOR_DATE"] = os.environ["GIT_COMMITTER_DATE"] = "2026-01-01T00:00:00Z"
    git("init", "--template=", "-b", "main")
    git("add", ".")
    git("-c", "user.name=fixture", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
    sha = git("rev-parse", "HEAD").decode().strip()
    if mode == "baseline":
        return sha.encode()
    if mode == "apply":
        downloaded = sys.stdin.buffer.read()
        git("apply", "--check", "-", data=downloaded)
        git("apply", "-", data=downloaded)
        assert (source / "calculator.py").read_bytes() == after
        assert git("diff", "--name-only") == b"calculator.py\n"
        return sha.encode()

    url = "https://github.com/example/calculator"
    settings = WorkerSettings(
        _env_file=None, workspace_root="/jobs",
        database_url="postgresql://test:unused@localhost/db?sslmode=require&channel_binding=require",
        allowed_repositories=[dict(repository_url=url, branch="main", commit_sha=sha)],
    )
    root = Path(settings.workspace_root)
    root.mkdir(exist_ok=True)
    deadline = Deadline(60)
    popen = subprocess.Popen

    def transport(args, **kwargs):
        if "clone" in args:
            assert args[-2] == url + ".git"
            args[-2] = source.as_uri()
            kwargs["env"]["GIT_ALLOW_PROTOCOL"] = "file"
        return popen(args, **kwargs)

    if mode == "orphan":
        # Emulate abrupt loss between Docker creation and the container_id commit.
        with workspace(root, job_id) as job:
            with sandbox(MagicMock(), settings, job_id, "crashed", job):
                os._exit(0)
    if mode in {"queue", "recover"}:
        from shared.database import create_database_engine, create_session_factory
        from shared.models import DebugJob
        from shared.config import WatchdogSettings
        from shared.enums import JobStatus
        from worker.jobs.consumer import run_once
        from worker.watchdog import scan
        from sqlalchemy import select

        # Passed via stdin by the guarded TEST_DATABASE_URL fixture. Never sent to the sibling.
        target = sys.stdin.buffer.read().decode()
        config = WatchdogSettings(database_url=target, _env_file=None, workspace_root="/jobs",
                                  job_execution_mode="sandbox", allowed_repositories=settings.allowed_repositories)
        engine = create_database_engine(config, direct=True)
        factory = create_session_factory(engine)
        try:
            with factory() as session:
                assert session.get(DebugJob, job_id) is not None
                if mode == "queue":
                    assert session.scalars(select(DebugJob.id).where(
                        DebugJob.status == JobStatus.PENDING)).all() == [job_id]
            if mode == "queue":
                with patch("subprocess.Popen", transport):
                    assert run_once(factory, "fixture-worker", settings=config, heartbeat_seconds=1)
            else:
                scan(factory, config)
                scan(factory, config)
            assert not (root / str(job_id)).exists()
            return b"done"
        finally:
            engine.dispose()

    with workspace(root, job_id) as job:
        with patch("subprocess.Popen", transport):
            assert _prepare(job, settings, url, "main", deadline) == sha
        repo = job.repository
        approved = {"calculator.py"}
        if mode == "generate":
            assert sys.stdin.buffer.read() == sha.encode()
            with sandbox(MagicMock(), settings, job_id, "fixture", job, deadline=deadline) as active:
                first = active.run_pytest()
                assert first.exit_code == 1 and b"1 failed" in first.stdout, first
                assert active.run_python("demo_edit.py").exit_code == 0
                second = active.run_pytest()
                assert second.exit_code == 0 and b"1 passed" in second.stdout, second
            return generate_patch(job, settings, sha, approved, deadline).encode()

        assert mode == "cases"

        def baseline_snapshot():
            return {p.relative_to(job.baseline): p.read_bytes()
                    for p in job.baseline.rglob("*") if p.is_file()}

        original = baseline_snapshot()

        def rejected(*, commit=sha, config=settings, expected=None):
            try:
                generate_patch(job, config, commit, approved, deadline)
            except PatchError as exc:
                if expected:
                    assert expected in str(exc)
                return
            raise AssertionError("unsafe patch accepted")

        assert generate_patch(job, settings, sha, approved, deadline) is None
        rejected(commit="0" * 40)
        (repo / ".git").mkdir()
        rejected()
        (repo / ".git").rmdir()
        (repo / "escape.py").symlink_to(job.baseline / "HEAD")
        rejected()
        (repo / "escape.py").unlink()
        (repo / "test_math.py").write_text("pass\n")
        rejected()
        (repo / "test_math.py").write_bytes((source / "test_math.py").read_bytes())
        (repo / "extra.py").write_text("value = 10")
        rejected()
        approved.update({"obsolete.py", "extra.py"})
        (repo / "calculator.py").write_bytes(after)
        (repo / "obsolete.py").unlink()
        rejected(config=settings.model_copy(update={"max_patch_size_bytes": 12}), expected="size limit")
        os.environ["GIT_EXTERNAL_DIFF"] = "false"
        os.environ["GIT_INDEX_FILE"] = "/tmp/missing/index"
        result = generate_patch(job, settings, sha, approved, deadline).encode()
        assert result == generate_patch(job, settings, sha, approved, deadline).encode()
        del os.environ["GIT_EXTERNAL_DIFF"], os.environ["GIT_INDEX_FILE"]
        assert baseline_snapshot() == original
        assert git("rev-parse", "HEAD").strip() == sha.encode()
        git("apply", "--check", "-", data=result)
        git("apply", "-", data=result)
        assert (source / "calculator.py").read_bytes() == after
        assert (source / "extra.py").read_bytes() == b"value = 10"
        assert not (source / "obsolete.py").exists()
        return b"verified"


if __name__ == "__main__":
    sys.stdout.buffer.write(fixture(sys.argv[1], UUID(sys.argv[2])))
