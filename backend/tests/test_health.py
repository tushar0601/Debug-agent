"""Tests for the public health endpoint and its API registration."""

from fastapi.testclient import TestClient
import pytest

from backend import main
from backend.main import app
from unittest.mock import MagicMock
from sqlalchemy.exc import OperationalError


def test_health_returns_ok() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"status": "ok"}


def test_health_is_registered_under_api_prefix_only() -> None:
    with TestClient(app) as client:
        assert client.get("/health").status_code == 404
        schema = client.get("/openapi.json").json()

    assert "/api/v1/health" in schema["paths"]
    assert "/health" not in schema["paths"]


def test_database_health_executes_select_one():
    with TestClient(app) as client:
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.return_value.scalar_one.return_value = 1
        app.state.database_engine = engine
        response = client.get("/api/v1/health/db")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "connected"}
    assert str(connection.execute.call_args.args[0]) == "SELECT 1"
    engine.connect.return_value.__exit__.assert_called_once()


def test_database_failure_is_sanitized_and_liveness_stays_available():
    with TestClient(app) as client:
        engine = MagicMock()
        engine.connect.side_effect = OperationalError("SELECT 1", {}, Exception("secret-password"))
        app.state.database_engine = engine
        response = client.get("/api/v1/health/db")
        assert client.get("/api/v1/health").status_code == 200
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert "secret-password" not in response.text


def test_query_failure_releases_connection_and_hides_error():
    with TestClient(app) as client:
        engine = MagicMock()
        connection = engine.connect.return_value.__enter__.return_value
        connection.execute.side_effect = OperationalError("SELECT 1", {}, Exception("private-database-detail"))
        app.state.database_engine = engine
        response = client.get("/api/v1/health/db")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert "private-database-detail" not in response.text
    engine.connect.return_value.__exit__.assert_called_once()


@pytest.mark.parametrize("fail_during_lifespan", [False, True])
def test_lifespan_disposes_engine_without_connecting_at_startup(monkeypatch, fail_during_lifespan):
    engine = MagicMock()
    monkeypatch.setattr(main, "create_database_engine", lambda settings: engine)

    def run_client():
        with TestClient(app) as client:
            assert client.get("/api/v1/health").status_code == 200
            scheduler = app.state.recovery_scheduler
            assert scheduler.running
            task, = scheduler.get_jobs()
            assert task.id == "job-recovery" and task.max_instances == 1 and task.coalesce
            assert task.trigger.interval.total_seconds() == 30
            assert task.args == (app.state.session_factory, 60)
            assert app.state.session_factory.kw["bind"] is engine
            engine.connect.assert_not_called()
            engine.dispose.assert_not_called()
            if fail_during_lifespan:
                raise RuntimeError("test lifespan failure")

    if fail_during_lifespan:
        with pytest.raises(RuntimeError, match="test lifespan failure"):
            run_client()
    else:
        run_client()
    assert not app.state.recovery_scheduler.running
    engine.dispose.assert_called_once()
