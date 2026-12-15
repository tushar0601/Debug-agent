"""Read-only job progress contracts with synthetic credentials and step payloads."""

from datetime import UTC, datetime
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.core.dependencies import (
    get_agent_step_repository, get_job_repository, get_user_repository,
)
from backend.app.core.security import create_access_token
from backend.main import app
from shared.enums import AgentStepStatus, UserRole
from shared.models import AgentStep, User
from shared.repositories.agent_step_repository import AgentStepRepository
from shared.repositories.job_repository import JobRepository


@pytest.fixture
def api():
    owner = User(id=uuid4(), role=UserRole.USER, is_active=True)
    users = MagicMock()
    users.get_by_id.return_value = owner
    jobs = MagicMock(spec=JobRepository)
    jobs.is_visible.return_value = True
    steps = MagicMock(spec=AgentStepRepository)
    row = AgentStep(
        id=uuid4(), job_id=uuid4(), step_number=2, tool_name="simulate_investigation",
        status=AgentStepStatus.COMPLETED, duration_ms=38, created_at=datetime.now(UTC),
        tool_input={"prompt": "private"}, tool_output={"summary": "private", "trace": "private"},
    )
    steps.list_after.return_value = [row]
    steps.get_by_id.return_value = row
    app.dependency_overrides[get_user_repository] = lambda: users
    app.dependency_overrides[get_job_repository] = lambda: jobs
    app.dependency_overrides[get_agent_step_repository] = lambda: steps
    try:
        with TestClient(app) as client:
            settings = app.state.settings
            client.cookies.set(settings.auth_cookie_name, create_access_token(owner.id, owner.role, settings))
            yield client, owner, jobs, steps, row, f"/api/v1/jobs/{row.job_id}/steps"
    finally:
        for dependency in (get_user_repository, get_job_repository, get_agent_step_repository):
            app.dependency_overrides.pop(dependency)


def test_progress_fields_and_cursor(api):
    client, owner, jobs, steps, row, path = api
    timeline = client.get(path, params={"after_step_index": 1})
    assert timeline.status_code == 200
    jobs.is_visible.assert_called_once_with(row.job_id, owner_id=owner.id)
    steps.list_after.assert_called_once_with(row.job_id, 1)
    detail = client.get(f"{path}/{row.id}")
    steps.get_by_id.assert_called_once_with(row.job_id, row.id)
    assert detail.status_code == 200
    assert timeline.json() == [detail.json()]
    assert set(detail.json()) == {"id", "job_id", "step_number", "tool_name", "status",
                                  "duration_ms", "summary", "created_at"}
    assert detail.json()["summary"] == "Simulated investigation completed."
    assert "private" not in detail.text
    assert timeline.headers["cache-control"] == detail.headers["cache-control"] == "no-store"


def test_unknown_tool_is_private_and_incomplete_steps_have_no_duration(api):
    client, _, _, _, row, path = api
    row.tool_name = "private-tool"
    row.status = AgentStepStatus.RUNNING
    row.duration_ms = None
    row.tool_output = None
    response = client.get(f"{path}/{row.id}")
    assert response.status_code == 200 and "private" not in response.text
    assert response.json()["tool_name"] is None and response.json()["duration_ms"] is None
    assert response.json()["summary"] == "Execution step running."


@pytest.mark.parametrize("cursor", ["-1", "1.5", "invalid", "2147483648"])
def test_invalid_cursor(api, cursor):
    client, _, _, steps, _, path = api
    assert client.get(path, params={"after_step_index": cursor}).status_code == 422
    steps.list_after.assert_not_called()


def test_missing_or_inaccessible_parent_blocks_step_queries(api):
    client, _, jobs, steps, row, path = api
    jobs.is_visible.return_value = False
    for url in (path, f"{path}/{row.id}"):
        response = client.get(url)
        assert response.status_code == 404 and response.json() == {"detail": "Job not found"}
    assert not steps.mock_calls


def test_authentication_required_before_job_lookup(api):
    client, owner, jobs, steps, row, path = api
    owner.is_active = False
    assert client.get(path).status_code == 401
    client.cookies.clear()
    for url in (path, f"{path}/{row.id}"):
        assert client.get(url).status_code == 401
    jobs.is_visible.assert_not_called()
    assert not steps.mock_calls


def test_only_read_routes_and_uuid_validation(api):
    client, _, _, steps, _, path = api
    assert client.get(path + "/invalid").status_code == 422
    assert client.get("/api/v1/jobs/invalid/steps").status_code == 422
    assert not steps.mock_calls
    routes = client.get("/openapi.json").json()["paths"]
    for suffix in ("", "/{step_id}"):
        assert set(routes["/api/v1/jobs/{id}/steps" + suffix]) == {"get"}
    assert "/api/v1/jobs/{id}/stream" not in routes
