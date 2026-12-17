"""Offline Docker lifecycle failures, independent of a running engine."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from docker.errors import DockerException, ImageNotFound, NotFound
from sqlalchemy.exc import SQLAlchemyError

from worker.sandbox import docker_manager as manager
from worker.sandbox.workspace_manager import Workspace, WorkspaceInUse, workspace


@pytest.fixture
def engine(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    job_id = uuid4()
    job = Workspace(root / str(job_id))
    job.repository.mkdir(parents=True)
    settings = SimpleNamespace(workspace_root=str(root), sandbox_image="test:v1",
                               max_command_output_bytes=6, job_timeout_seconds=300,
                               sandbox_command_timeout_seconds=30, max_workspace_size_mb=250,
                               sandbox_memory_limit_mb=512, sandbox_cpu_limit=1.0,
                               sandbox_pids_limit=64, sandbox_tmpfs_limit_mb=64)
    monkeypatch.setattr(manager, "prepare_permissions", MagicMock())
    monkeypatch.setattr(manager, "check_runtime_storage", MagicMock())
    client = MagicMock()
    monkeypatch.setattr(manager.docker, "from_env", lambda **kwargs: client)
    worker = client.containers.get.return_value
    worker.attrs = {"Mounts": [dict(Type="bind", Source="/host/jobs", Destination=str(root), RW=True)]}
    container = client.containers.create.return_value
    container.id = "a" * 64
    container.client = client
    container.top.return_value = {"Processes": [["1"]]}

    def exec_create(container_id, command, **kwargs):
        if manager._PROBE in command:
            (job.repository / command[-2]).write_text("ok", encoding="ascii")
        return {"Id": "exec"}

    client.api.exec_create.side_effect = exec_create
    container.status = "running"
    container.attrs = {"Mounts": [dict(Type="bind", Source=f"/host/jobs/{job_id}/repository",
                                      Destination="/workspace", RW=True)]}
    client.api.exec_start.return_value = iter_stream([(b"1234", None), (None, b"xyz"), (b"5", None)])
    client.api.exec_inspect.return_value = {"Running": False, "ExitCode": 0}
    factory = MagicMock()
    return SimpleNamespace(client=client, container=container, worker=worker, job=job,
                           factory=factory, args=(factory, settings, job_id, "owner", job))


def iter_stream(chunks):
    yield from chunks


def test_bounded_demux_and_cleanup_on_consumer_failure(engine):
    with pytest.raises(RuntimeError, match="consumer stopped"):
        with manager.sandbox(*engine.args) as active:
            assert active.probe.duration_seconds > 0
            assert active.probe == manager.CommandResult(0, b"1234", b"xy", True,
                                                         active.probe.duration_seconds)
            assert not list(engine.job.repository.iterdir())
            assert engine.factory.begin.return_value.__exit__.called
            raise RuntimeError("consumer stopped")
    engine.container.stop.assert_called_once()
    engine.container.remove.assert_called_once_with(force=True, v=True)
    engine.client.close.assert_called_once()


@pytest.mark.parametrize("failure", ["daemon", "image", "mount", "cross_job"])
def test_fails_before_creation(engine, failure):
    if failure == "daemon":
        engine.client.ping.side_effect = DockerException("sensitive")
    elif failure == "image":
        engine.client.images.get.side_effect = ImageNotFound("sensitive")
    elif failure == "mount":
        engine.worker.attrs["Mounts"].clear()
    else:
        engine.args = (*engine.args[:2], uuid4(), *engine.args[3:])
    with pytest.raises(manager.SandboxError) as error, manager.sandbox(*engine.args):
        pytest.fail("unexpected sandbox")
    assert "sensitive" not in str(error.value)
    engine.client.containers.create.assert_not_called()
    engine.client.close.assert_called_once()


@pytest.mark.parametrize("failure", ["database", "start", "extra_bind", "status", "probe"])
def test_cleanup_after_partial_initialization(engine, failure):
    if failure == "database":
        engine.factory.begin.side_effect = SQLAlchemyError("sensitive")
    elif failure == "start":
        engine.container.start.side_effect = DockerException("sensitive")
    elif failure == "extra_bind":
        engine.container.attrs["Mounts"].append({"Destination": "/other"})
    elif failure == "status":
        engine.container.status = "exited"
    else:
        engine.client.api.exec_inspect.return_value["ExitCode"] = 1
    with pytest.raises(manager.SandboxError) as error, manager.sandbox(*engine.args):
        pytest.fail("unexpected sandbox")
    assert "sensitive" not in str(error.value)
    if failure == "database":
        engine.container.start.assert_not_called()
    if failure != "probe":
        engine.client.api.exec_create.assert_not_called()
    assert not list(engine.job.repository.iterdir())
    engine.container.remove.assert_called_once()


@pytest.mark.parametrize("same_attempt", [True, False])
def test_create_response_lost_only_removes_matching_attempt(engine, same_attempt):
    def lost_response(image, **options):
        engine.container.labels = options["labels"].copy()
        if not same_attempt:
            engine.container.labels[manager.ATTEMPT_LABEL] = "different"
        engine.client.containers.get.return_value = engine.container
        raise DockerException("lost response")

    engine.client.containers.create.side_effect = lost_response
    with pytest.raises(manager.SandboxError), manager.sandbox(*engine.args):
        pytest.fail("unexpected sandbox")
    assert engine.container.remove.called == same_attempt
    assert engine.container.stop.called == same_attempt


def test_cleanup_can_repeat_and_force_remove_after_stop_error(engine):
    engine.container.stop.side_effect = [DockerException("stop failed"), NotFound("gone")]
    for _ in range(2):
        manager._cleanup(engine.client, engine.container, "test", {})
    engine.container.remove.assert_called_once_with(force=True, v=True)


def test_uncertain_removal_preserves_workspace_for_recovery(engine, tmp_path):
    engine.container.remove.side_effect = DockerException("sensitive")
    with pytest.raises(WorkspaceInUse), workspace(tmp_path.resolve(), uuid4()) as job:
        manager._cleanup(engine.client, engine.container, "test", {})
    assert job.repository.exists()


@pytest.mark.parametrize("script", [
    "../test.py", "/tmp/test.py", "-c", "-c.py", "./test.py", "x.py;id.py", "x.py -v",
    "dir\\escape.py", "x.py\nnext.py", "bad\x00.py", ".git/thing.py", "tests//test.py",
    "python", "test.sh", "", None,
])
def test_script_path_cannot_supply_flags_or_escape(engine, script):
    with manager.sandbox(*engine.args) as active:
        with pytest.raises(manager.SandboxError, match="relative Python"):
            active.run_python(script)
        assert engine.client.api.exec_create.call_count == 1  # Only the workspace probe.


def test_command_interface_and_limits(engine):
    engine.args[1].sandbox_cpu_limit = 0.5
    with manager.sandbox(*engine.args) as active:
        options = engine.client.containers.create.call_args.kwargs
        assert options["nano_cpus"] == 500_000_000
        assert options["user"] == "10001:10001" and options["privileged"] is False
        assert options["mem_limit"] == options["memswap_limit"] == 512 * 1024**2
        assert options["pids_limit"] == 64
        assert "noexec" in options["tmpfs"]["/tmp"]
        assert options["ulimits"][0]["Hard"] == 250_000_000
        engine.client.api.exec_start.return_value = iter_stream([(None, b"failed")])
        engine.client.api.exec_inspect.return_value["ExitCode"] = 2
        result = active.run_python("lib/test_file.py")
        assert result.exit_code == 2 and not result.timed_out
        assert result.stderr == b"failed" and not result.truncated
        assert engine.client.api.exec_create.call_args.args[1] == [
            "python", "-B", "-u", "/workspace/lib/test_file.py"]
        active.run_pytest()
        assert "pytest" in engine.client.api.exec_create.call_args.args[1]
    with pytest.raises(manager.SandboxError, match="no longer available"):
        active.run_pytest()


def test_expired_job_stops_before_exec(engine):
    deadline = manager.Deadline(300)
    with manager.sandbox(*engine.args, deadline=deadline) as active:
        deadline.end = 0
        engine.container.status = "exited"
        result = active.run_pytest()
        assert result.timed_out and result.exit_code is None
        assert engine.client.api.exec_create.call_count == 1
        engine.container.kill.assert_called_once()
        with pytest.raises(manager.SandboxError, match="no longer available"):
            active.run_pytest()


def test_unconfirmed_kill_is_not_reported_as_successful_timeout(engine):
    deadline = manager.Deadline(300)
    with manager.sandbox(*engine.args, deadline=deadline) as active:
        deadline.end = 0
        engine.container.kill.side_effect = DockerException("private")
        with pytest.raises(manager.SandboxError, match="termination could not be confirmed"):
            active.run_pytest()
    engine.container.remove.assert_called_once()


def test_background_process_retires_container(engine):
    with manager.sandbox(*engine.args) as active:
        engine.container.top.return_value = {"Processes": [["1"], ["2"]]}
        engine.container.kill.side_effect = lambda: setattr(engine.container, "status", "exited")
        with pytest.raises(manager.SandboxError, match="background processes"):
            active.run_python("example.py")
        engine.container.kill.assert_called_once()



def test_kill_preserves_output_when_stream_closes_with_error(engine):
    from threading import Event

    stopped = Event()

    def stream():
        yield (b"started", None)
        stopped.wait(timeout=3)
        raise DockerException("exec disconnected")

    def kill():
        engine.container.status = "exited"
        stopped.set()

    with manager.sandbox(*engine.args) as active:
        engine.client.api.exec_start.return_value = stream()
        engine.container.kill.side_effect = kill
        engine.args[1].sandbox_command_timeout_seconds = 0.2
        result = active.run_python("slow.py")
        assert result.timed_out and result.truncated and result.stdout == b"starte"
        assert result.exit_code is None
        assert "disconnected" not in result.error


def test_job_deadline_overrides_long_command_timeout(engine):
    from threading import Event

    stopped = Event()
    deadline = manager.Deadline(300)

    def stream():
        stopped.wait(timeout=3)
        yield (None, b"")

    def kill():
        engine.container.status = "exited"
        stopped.set()

    with manager.sandbox(*engine.args, deadline=deadline) as active:
        engine.client.api.exec_start.return_value = stream()
        engine.container.kill.side_effect = kill
        deadline.end = manager.monotonic() + 0.2
        result = active.run_pytest()
        assert result.timed_out and result.duration_seconds < 2
        assert stopped.is_set()



def test_cancellation_stops_inflight_command(engine):
    from worker.jobs.cancellation import JobInterrupted

    deadline = manager.Deadline(300)
    with manager.sandbox(*engine.args, deadline=deadline) as active:
        def interrupt():
            deadline.interrupted.set()
            yield (b"started", None)

        engine.container.kill.side_effect = lambda: setattr(engine.container, "status", "exited")
        engine.client.api.exec_start.return_value = interrupt()
        with pytest.raises(JobInterrupted):
            active.run_pytest()
        engine.container.kill.assert_called_once()
    engine.container.remove.assert_called_once()

