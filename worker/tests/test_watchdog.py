"""Offline reconciliation checks. No Docker daemon or database access."""

from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from docker.errors import NotFound

from worker import watchdog
from worker.sandbox.workspace_manager import WorkspaceInUse


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    job = uuid4()
    path = root / str(job)
    path.mkdir()
    (path / "repository").mkdir()
    other = root / str(uuid4())
    other.mkdir()
    client = MagicMock()
    container = MagicMock()
    container.id = "a" * 64
    container.name = f"debugagent-sandbox-{job}"
    container.labels = {watchdog.JOB_LABEL: str(job), watchdog.MANAGED_LABEL: "true",
                        watchdog.ATTEMPT_LABEL: uuid4().hex}
    container.attrs = {"Mounts": [{"Type": "bind", "Destination": "/workspace",
                                   "Source": f"/host/jobs/{job}/repository"}]}
    client.containers.list.return_value = [container]
    client.containers.get.return_value = container
    jobs = MagicMock()
    jobs.terminal_resources.return_value = {job: None}
    monkeypatch.setattr(watchdog, "JobRepository", lambda session: jobs)
    monkeypatch.setattr(watchdog, "workspace_source", lambda *a: PurePosixPath("/host/jobs"))
    return SimpleNamespace(client=client, item=container, jobs=jobs, job=job, path=path, other=other,
                           args=(MagicMock(), client, root))


def test_cleanup_before_id_persistence_and_repeated_scan(case):
    watchdog.reconcile(*case.args)
    case.item.stop.assert_called_once()
    case.item.remove.assert_called_once()
    assert not case.path.exists() and case.other.is_dir()
    case.client.containers.list.return_value = []
    case.client.containers.get.side_effect = NotFound("gone")
    case.jobs.terminal_resources.return_value = {}
    watchdog.reconcile(*case.args)
    assert case.other.is_dir()


@pytest.mark.parametrize("invalid", ["healthy", "name", "label", "mount", "recorded", "attempt"])
def test_do_not_remove_unverified_or_active_resources(case, invalid):
    if invalid == "healthy":
        case.jobs.terminal_resources.return_value = {}
    elif invalid == "name":
        case.item.name = "unrelated"
    elif invalid == "label":
        case.item.labels[watchdog.JOB_LABEL] = "../outside"
    elif invalid == "mount":
        case.item.attrs["Mounts"][0]["Source"] = "/unrelated"
    elif invalid == "recorded":
        case.jobs.terminal_resources.return_value = {case.job: "b" * 64}
    else:
        case.item.labels.pop(watchdog.ATTEMPT_LABEL)
    watchdog.reconcile(*case.args)
    assert case.path.is_dir() and case.other.is_dir()
    case.item.stop.assert_not_called()
    case.item.remove.assert_not_called()


def test_terminal_workspace_without_container(case):
    case.client.containers.list.return_value = []
    case.client.containers.get.side_effect = NotFound("gone")
    watchdog.reconcile(*case.args)
    assert not case.path.exists() and case.other.is_dir()


def test_uncertain_container_keeps_directory_until_next_scan(case, monkeypatch, caplog):
    remove = MagicMock(side_effect=[WorkspaceInUse("secret path"), None])
    monkeypatch.setattr(watchdog, "remove_container", remove)
    watchdog.reconcile(*case.args)
    assert case.path.exists() and "secret path" not in caplog.text
    watchdog.reconcile(*case.args)
    assert not case.path.exists()


def test_database_failure_skips_docker(case, monkeypatch, caplog):
    case.jobs.recover_stale.side_effect = RuntimeError("secret")
    connect = MagicMock()
    monkeypatch.setattr(watchdog.docker, "from_env", connect)
    watchdog.scan(case.args[0], SimpleNamespace(job_heartbeat_stale_seconds=60))
    connect.assert_not_called()
    assert "secret" not in caplog.text

