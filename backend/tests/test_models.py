"""Model contract checks; live PostgreSQL enforcement is tested with migrations."""

from uuid import UUID

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint, create_mock_engine, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from shared.enums import AgentStepStatus, JobStatus, UserRole
from shared.models import AgentStep, Base, DebugJob, User


EXPECTED_COLUMNS = {
    "users": "id username password_hash role is_active daily_job_limit expires_at created_at updated_at",
    "debug_jobs": "id user_id repository_url branch commit_sha issue_description status final_patch final_summary test_results error_message input_tokens output_tokens worker_id heartbeat_at cancel_requested container_id started_at completed_at created_at updated_at",
    "agent_steps": "id job_id step_number tool_name tool_input tool_output status duration_ms created_at",
}
NULLABLE_COLUMNS = {
    "users": {"expires_at"},
    "debug_jobs": set("commit_sha final_patch final_summary test_results error_message worker_id heartbeat_at container_id started_at completed_at".split()),
    "agent_steps": {"tool_output", "duration_ms"},
}


@pytest.mark.parametrize("name", EXPECTED_COLUMNS)
def test_columns_nullability_and_postgres_types(name):
    table = Base.metadata.tables[name]
    assert set(table.columns.keys()) == set(EXPECTED_COLUMNS[name].split())
    assert {column.name for column in table.columns if column.nullable} == NULLABLE_COLUMNS[name]
    assert str(table.c.id.type.compile(dialect=postgresql.dialect())) == "UUID"
    assert list(table.primary_key.columns.keys()) == ["id"]
    assert isinstance(table.c.id.default.arg(None), UUID)
    for column in table.columns:
        if column.name.endswith("_at"):
            assert column.type.timezone is True
    ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    for column_name in ("test_results", "tool_input", "tool_output"):
        if column_name in table.c:
            assert isinstance(table.c[column_name].type, postgresql.JSONB)
            assert table.c[column_name].type.none_as_null is True


def test_postgres_schema_compiles_with_native_enums():
    statements = []
    dialect = postgresql.dialect()
    engine = create_mock_engine("postgresql+psycopg://", lambda sql, *args, **kwargs: statements.append(str(sql.compile(dialect=dialect))))
    Base.metadata.create_all(engine)  # Mock engine records DDL; no database is contacted.
    assert len([s for s in statements if s.startswith("CREATE TYPE")]) == 3
    assert len([s for s in statements if "CREATE TABLE" in s]) == 3
    assert User.__table__.c.role.type.enums == [role.value for role in UserRole]
    assert DebugJob.__table__.c.status.type.enums == [status.value for status in JobStatus]
    assert AgentStep.__table__.c.status.type.enums == [status.value for status in AgentStepStatus]


def test_required_indexes_and_unique_constraints():
    indexes = {index.name: index for index in DebugJob.__table__.indexes}
    assert tuple(indexes["ix_debug_jobs_status_created_at"].columns.keys()) == ("status", "created_at")
    assert tuple(indexes["ix_debug_jobs_user_id_created_at"].columns.keys()) == ("user_id", "created_at")
    active = indexes["uq_debug_jobs_active_user"]
    assert active.unique is True
    ddl = str(CreateIndex(active).compile(dialect=postgresql.dialect()))
    assert "(user_id) WHERE status IN ('PENDING', 'RUNNING')" in ddl
    for model, columns in ((User, ("username",)), (AgentStep, ("job_id", "step_number"))):
        assert any(isinstance(c, UniqueConstraint) and tuple(c.columns.keys()) == columns
                   for c in model.__table__.constraints)


def test_nonnegative_and_positive_checks():
    checks = {str(c.sqltext) for table in Base.metadata.tables.values()
              for c in table.constraints if isinstance(c, CheckConstraint)}
    assert checks == {"daily_job_limit >= 0", "input_tokens >= 0", "output_tokens >= 0",
                      "step_number >= 1", "duration_ms >= 0"}


def test_defaults_and_update_policy():
    for model in (User, DebugJob, AgentStep):
        assert str(model.__table__.c.created_at.server_default.arg) == "now()"
    for model in (User, DebugJob):
        assert str(model.__table__.c.updated_at.server_default.arg) == "now()"
        assert str(model.__table__.c.updated_at.onupdate.arg) == "now()"
    for model, column, value in ((User, "role", "'USER'"), (User, "is_active", "true"),
                                 (DebugJob, "status", "'PENDING'"), (DebugJob, "input_tokens", "0"),
                                 (DebugJob, "output_tokens", "0"), (DebugJob, "cancel_requested", "false"),
                                 (AgentStep, "status", "'RUNNING'")):
        assert str(model.__table__.c[column].server_default.arg) == value
    assert User.__table__.c.daily_job_limit.server_default is None


def test_bidirectional_relationships_and_history_preservation():
    user = User(username="tester", password_hash="test-only", daily_job_limit=3)
    job = DebugJob(user=user, repository_url="https://github.com/example/repo", branch="main", issue_description="Example")
    step = AgentStep(job=job, step_number=1, tool_name="read_file", tool_input={"path": "app.py"})
    assert user.jobs == [job]
    assert job.steps == [step]
    assert step.tool_output is None
    assert step.duration_ms is None
    for model, relation in ((User, "jobs"), (DebugJob, "steps")):
        relationship = inspect(model).relationships[relation]
        assert relationship.passive_deletes == "all"
        assert "delete" not in relationship.cascade
        assert "delete-orphan" not in relationship.cascade
    for model, target in ((DebugJob, "users.id"), (AgentStep, "debug_jobs.id")):
        fk, = model.__table__.foreign_keys
        assert fk.target_fullname == target
        assert fk.ondelete == "RESTRICT"
