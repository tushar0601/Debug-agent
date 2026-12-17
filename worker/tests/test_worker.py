"""Offline worker tests. No database or network calls."""

from contextlib import nullcontext
from threading import Event, get_ident
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import OperationalError

from shared.config import WorkerSettings
from worker import main
from worker.jobs import consumer, executor
from worker.jobs.heartbeat import heartbeat


@pytest.mark.parametrize("fail_at,count", [(None, 3), (1, 1), (2, 2), (3, 3)])
def test_simulation_is_explicit_and_stops_on_failure(monkeypatch, fail_at, count):
    waits = []
    monkeypatch.setattr(executor, "sleep", waits.append)
    steps = list(executor.simulate(uuid4(), fail_at=fail_at))
    assert len(steps) == count and waits == [1] * count
    assert all(step.name.startswith("simulate_") and "Simulated" in step.summary for step in steps)
    assert steps[-1].failed == (fail_at is not None)
    assert all(not step.failed for step in steps[:-1])


def test_idle_queue_skips_execution(monkeypatch):
    repo = MagicMock()
    repo.claim_next.return_value = None
    monkeypatch.setattr(consumer, "JobRepository", lambda session: repo)
    execute = MagicMock()
    assert not consumer.run_once(MagicMock(), "worker", execute)
    execute.assert_not_called()
    repo.finish.assert_not_called()


def test_unexpected_failure_is_sanitized(monkeypatch, caplog):
    repo = MagicMock()
    job_id = uuid4()
    repo.claim_next.return_value = job_id
    monkeypatch.setattr(consumer, "JobRepository", lambda session: repo)
    execute = MagicMock(side_effect=RuntimeError("private exception data"))
    assert consumer.run_once(MagicMock(), "worker", execute)
    repo.finish.assert_called_once_with(job_id, "worker", summary=None, error=consumer.FAILURE, timed_out=False)
    assert "private exception data" not in caplog.text + consumer.FAILURE


@pytest.mark.parametrize("idle_result", [False, OperationalError("private sql", {}, Exception())])
def test_poll_only_when_idle_or_unavailable(monkeypatch, caplog, idle_result):
    stop = Event()
    run = MagicMock(side_effect=[True, idle_result])
    monkeypatch.setattr(consumer, "run_once", run)
    wait = MagicMock(side_effect=lambda seconds: stop.set())
    monkeypatch.setattr(stop, "wait", wait)
    consumer.consume(MagicMock(), "probe", 4, stop, timeout_seconds=17)
    assert run.call_args.kwargs["timeout_seconds"] == 17
    assert run.call_count == 2
    wait.assert_called_once_with(4)
    assert "private sql" not in caplog.text


def test_main_uses_unique_process_id_and_disposes_engine(monkeypatch):
    settings = WorkerSettings(
        database_url="postgresql://demo:dummy@localhost/test?sslmode=require&channel_binding=require",
        worker_poll_interval_seconds=7, worker_heartbeat_interval_seconds=7,
        job_heartbeat_stale_seconds=60, job_timeout_seconds=42, _env_file=None,
    )
    engine = MagicMock()
    monkeypatch.setattr(main, "get_worker_settings", lambda: settings)
    monkeypatch.setattr(main, "create_database_engine", lambda config: engine)
    monkeypatch.setattr(main.signal, "signal", MagicMock())
    consume = MagicMock()
    monkeypatch.setattr(main, "consume", consume)
    assert main.main() == main.main() == 0
    first, second = consume.call_args_list
    assert UUID(first.args[1]) != UUID(second.args[1])
    assert first.kwargs["timeout_seconds"] == 42
    assert first.kwargs["heartbeat_seconds"] == 7
    assert first.args[2] == 7 and engine.dispose.call_count == 2


def test_simulated_wait_stops_at_deadline(monkeypatch):
    from worker.jobs import cancellation

    clock = [100.0]
    monkeypatch.setattr(cancellation, "monotonic", lambda: clock[0])
    monkeypatch.setattr(executor, "monotonic", lambda: clock[0])
    monkeypatch.setattr(executor, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    deadline = cancellation.Deadline(2)
    clock[0] += 0.25
    steps = list(executor.simulate(uuid4(), deadline=deadline))
    assert len(steps) == 1 and steps[0].duration_ms == 1000
    assert clock[0] == 102.0 and deadline.expired()


def test_timeout_closes_executor_without_writing_late_steps(monkeypatch):
    from worker.jobs import cancellation

    clock = [0]
    monkeypatch.setattr(cancellation, "monotonic", lambda: clock[0])
    repo = MagicMock()
    job_id = uuid4()
    repo.claim_next.return_value = job_id
    monkeypatch.setattr(consumer, "JobRepository", lambda session: repo)
    closed = Event()

    def delayed(job_id):
        try:
            clock[0] += 6
            yield executor.StepResult("late", "late", 6000)
        finally:
            closed.set()

    factory = MagicMock()
    assert consumer.run_once(factory, "probe", delayed, timeout_seconds=5)
    assert closed.is_set()
    assert factory.begin.call_count == 2
    assert repo.finish.call_args.kwargs["timed_out"] is True


def test_heartbeat_uses_independent_thread_and_stops_on_lost_ownership(monkeypatch, caplog):
    main_thread = get_ident()
    factory = MagicMock()
    ticks = []

    def renew(repo, job_id, worker_id):
        ticks.append((get_ident(), job_id, worker_id))
        if len(ticks) == 1:
            raise OperationalError("sensitive statement", {}, Exception("private detail"))
        return len(ticks) == 2

    monkeypatch.setattr("worker.jobs.heartbeat.JobRepository.heartbeat", renew)
    job_id = uuid4()
    with heartbeat(factory, job_id, "owner", 0.01) as lost:
        assert lost.wait(3)
    assert len(ticks) == factory.begin.call_count == 3
    assert all(tid != main_thread and jid == job_id and owner == "owner" for tid, jid, owner in ticks)
    assert "sensitive statement" not in caplog.text and "private detail" not in caplog.text


def test_heartbeat_loss_closes_blocking_executor_before_progress(monkeypatch):
    factory = MagicMock()
    repo = MagicMock()
    repo.claim_next.return_value = uuid4()
    monkeypatch.setattr(consumer, "JobRepository", lambda session: repo)
    lost = Event()
    closed = Event()
    monkeypatch.setattr(consumer, "heartbeat", lambda *args: nullcontext(lost))

    def blocked(job_id):
        try:
            lost.set()
            yield executor.StepResult("late", "discarded", 0)
        finally:
            closed.set()

    assert consumer.run_once(factory, "probe", blocked, heartbeat_seconds=0.01)
    assert lost.is_set() and closed.is_set()
    repo.finish.assert_not_called()
    assert factory.begin.call_count == 1


def test_heartbeat_continues_while_executor_is_blocked(monkeypatch):
    """No executor step can trigger the two renewals that unblock this test."""
    factory = MagicMock()
    repo = MagicMock()
    job_id = uuid4()
    repo.claim_next.return_value = job_id
    monkeypatch.setattr(consumer, "JobRepository", lambda session: repo)
    steps = MagicMock()
    monkeypatch.setattr(consumer, "AgentStepRepository", lambda session: steps)
    started = Event()
    renewed = Event()
    owners = []

    def tick(repository, claimed_id, worker_id):
        if started.is_set():
            owners.append((claimed_id, worker_id))
            if len(owners) >= 2:
                renewed.set()
        return True

    monkeypatch.setattr("worker.jobs.heartbeat.JobRepository.heartbeat", tick)

    def blocked(claimed_id):
        started.set()
        if renewed.wait(3):
            yield executor.StepResult("simulate_preparation", "simulated", 1)

    assert consumer.run_once(factory, "probe", blocked, heartbeat_seconds=0.01)
    assert owners[:2] == [(job_id, "probe"), (job_id, "probe")]
    steps.append_if_owned.assert_called_once()
    repo.finish.assert_called_once_with(job_id, "probe", summary=consumer.SUCCESS, error=None, timed_out=False)


@pytest.mark.parametrize("failure, message", [
    (executor.PreparationError("Repository or branch is not approved"), "not approved"),
    (executor.PreparationError("Repository preparation timed out"), "timed out"),
    (executor.PreparationError("Unable to retrieve the repository or branch"), "retrieve"),
    (executor.WorkspaceError("Repository size limit exceeded"), "size limit"),
    (executor.SandboxError("Docker daemon unavailable"), "daemon unavailable"),
    (executor.SandboxError("Sandbox image unavailable"), "image unavailable"),
    (executor.PatchError("private path"), "verified patch"),
    (RuntimeError("private path"), "execution failed"),
])
def test_repository_failure_redaction_and_cleanup(monkeypatch, failure, message):
    from worker.jobs.cancellation import Deadline

    monkeypatch.setattr(executor, "prepare_repository", MagicMock(side_effect=failure))
    steps = []
    result = executor.execute_repository(MagicMock(), MagicMock(), uuid4(), "worker", Deadline(5), steps.append)
    assert message in result.failure.value
    assert steps[0].failed and steps[-1].name == "cleanup"
    assert "private path" not in str(steps)


@pytest.mark.parametrize("scenario", ["pass", "dependency", "command_timeout", "cancel", "deadline", "cleanup"])
def test_repository_execution_stops_safely(scenario, monkeypatch):
    from worker.jobs.cancellation import Deadline
    from worker.sandbox.docker_manager import CommandResult

    factory, job, active = MagicMock(), MagicMock(), MagicMock()
    steps = []
    deadline = Deadline(10)
    repo = MagicMock()
    monkeypatch.setattr(executor, "JobRepository", lambda session: repo)
    prepare = MagicMock()
    prepare.__enter__.return_value = job
    docker = MagicMock()
    docker.__enter__.return_value = active

    def run():
        if scenario == "deadline":
            deadline.end = 0
        if scenario == "cancel":
            deadline.interrupted.set()
        return CommandResult(0, b"2 passed in 0.10s", b"secret", False, 0.1,
                             scenario == "command_timeout", "missing" if scenario == "dependency" else None)

    def checkout(*args, on_clone, **kwargs):
        on_clone()
        return prepare

    active.run_pytest.side_effect = run
    if scenario == "cleanup":
        prepare.__exit__.side_effect = executor.WorkspaceError("Workspace cleanup failed")
    monkeypatch.setattr(executor, "prepare_repository", checkout)
    monkeypatch.setattr(executor, "sandbox", lambda *args, **kwargs: docker)
    patch = MagicMock(return_value=None)
    monkeypatch.setattr(executor, "generate_patch", patch)
    result = executor.execute_repository(factory, MagicMock(), uuid4(), "worker", deadline, steps.append)
    prepare.__exit__.assert_called_once()
    docker.__exit__.assert_called_once()
    assert "secret" not in str(steps)
    if scenario in {"pass", "cleanup"}:
        assert repo.record_tests.call_args.args[-1]["passed"] == 2
        assert steps[-1].name == "cleanup" and steps[-1].failed == (scenario == "cleanup")
        assert (result.failure is None) == (scenario == "pass")
        patch.assert_called_once()
    else:
        assert result.failure is not None
        patch.assert_not_called()
    repo.record_patch.assert_not_called()


@pytest.mark.parametrize("state,ownership_lost", [(True, False), (None, True)])
def test_heartbeat_interrupts_blocking_work(monkeypatch, state, ownership_lost):
    repo = MagicMock()
    repo.heartbeat.return_value = True
    repo.cancellation_state.return_value = state
    monkeypatch.setattr("worker.jobs.heartbeat.JobRepository", lambda session: repo)
    signal = Event()
    with heartbeat(MagicMock(), uuid4(), "worker", 0.01, interrupt=signal) as lost:
        assert signal.wait(2)
        assert lost.is_set() == ownership_lost
