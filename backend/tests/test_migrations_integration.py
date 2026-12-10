"""Opt-in destructive tests: only a distinct, empty disposable database is accepted."""

from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, UniqueConstraint, inspect, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from shared.config import ROOT_DIR
from shared.database import create_database_engine, get_test_database_settings
from shared.enums import AgentStepStatus, JobStatus, UserRole
from shared.models import AgentStep, Base, DebugJob, User

pytestmark = pytest.mark.integration
TABLES = {"users", "debug_jobs", "agent_steps"}
ENUMS = {"user_role", "job_status", "agent_step_status"}


def require_empty_target(connection):
    inspector = inspect(connection)
    tables = set(inspector.get_table_names(schema="public"))
    if tables - TABLES - {"alembic_version"}:
        pytest.fail("Disposable test database contains unrelated tables; no destructive tests performed")
    if inspector.get_view_names(schema="public") or inspector.get_materialized_view_names(schema="public"):
        pytest.fail("Disposable test database contains views; no destructive tests performed")
    if {item["name"] for item in inspector.get_enums(schema="public")} - ENUMS:
        pytest.fail("Disposable test database contains unrelated enum types")
    for name in TABLES & tables:
        # Names come only from the fixed allowlist above.
        if connection.scalar(text(f'SELECT EXISTS (SELECT 1 FROM "{name}" LIMIT 1)')):
            pytest.fail("Disposable test database contains application data; refusing to delete it")


def verify_schema(connection):
    inspector = inspect(connection)
    assert set(inspector.get_table_names()) == TABLES | {"alembic_version"}
    enums = {item["name"]: item["labels"] for item in inspector.get_enums()}
    assert enums == {
        "user_role": [item.value for item in UserRole],
        "job_status": [item.value for item in JobStatus],
        "agent_step_status": [item.value for item in AgentStepStatus],
    }
    for name, table in Base.metadata.tables.items():
        columns = {item["name"]: item for item in inspector.get_columns(name)}
        assert set(columns) == set(table.c.keys())
        for column in table.columns:
            actual = columns[column.name]
            assert actual["nullable"] == column.nullable
            assert str(actual["type"].compile(dialect=connection.dialect)) == str(column.type.compile(dialect=connection.dialect))
            assert (actual["default"] is not None) == (column.server_default is not None)
        assert inspector.get_pk_constraint(name)["constrained_columns"] == ["id"]
        expected_checks = {item.name for item in table.constraints if isinstance(item, CheckConstraint)}
        assert {item["name"] for item in inspector.get_check_constraints(name)} == expected_checks
        expected_uniques = {tuple(item.columns.keys()) for item in table.constraints if isinstance(item, UniqueConstraint)}
        assert {tuple(item["column_names"]) for item in inspector.get_unique_constraints(name)} == expected_uniques
        expected_fks = {(fk.parent.name, fk.column.table.name, fk.column.name) for fk in table.foreign_keys}
        actual_fks = inspector.get_foreign_keys(name)
        assert {(fk["constrained_columns"][0], fk["referred_table"], fk["referred_columns"][0]) for fk in actual_fks} == expected_fks
        assert all(fk["options"]["ondelete"] == "RESTRICT" for fk in actual_fks)
        indexes = {item["name"]: item for item in inspector.get_indexes(name) if not item.get("duplicates_constraint")}
        assert set(indexes) == {index.name for index in table.indexes}
        for index in table.indexes:
            assert indexes[index.name]["column_names"] == list(index.columns.keys())
            assert indexes[index.name]["unique"] == index.unique
    active_index = next(item for item in inspector.get_indexes("debug_jobs") if item["name"] == "uq_debug_jobs_active_user")
    predicate = active_index["dialect_options"]["postgresql_where"]
    assert "PENDING" in predicate and "RUNNING" in predicate


def verify_constraints_and_relationships(connection):
    # All probe data is rolled back, even if an assertion fails.
    with Session(bind=connection) as session:
        user = User(username="migration-probe", password_hash="test-only", daily_job_limit=3)
        job = DebugJob(user=user, repository_url="https://github.com/example/repo", branch="main", issue_description="probe")
        step = AgentStep(job=job, step_number=1, tool_name="read_file", tool_input={"path": "app.py"})
        session.add(user)
        session.flush()
        assert user.role == UserRole.USER and user.is_active is True
        assert job.status == JobStatus.PENDING and job.input_tokens == job.output_tokens == 0
        assert job.cancel_requested is False
        assert step.status == AgentStepStatus.RUNNING and step.duration_ms is None and step.tool_output is None
        assert user.created_at.tzinfo is not None and job.updated_at.tzinfo is not None
        user_id, job_id, step_id = user.id, job.id, step.id
        session.expire_all()
        assert session.get(User, user_id).jobs[0].id == job_id
        assert session.get(DebugJob, job_id).steps[0].id == step_id
        assert session.scalar(text("SELECT tool_output IS NULL FROM agent_steps")) is True

        def reject(statement, parameters, constraint, sqlstate):
            with pytest.raises(IntegrityError) as error:
                with session.begin_nested():
                    session.execute(text(statement), parameters)
            expected_states = (sqlstate,) if isinstance(sqlstate, str) else sqlstate
            assert error.value.orig.sqlstate in expected_states
            if constraint:
                assert error.value.orig.diag.constraint_name == constraint

        reject("INSERT INTO users (id, username, password_hash, daily_job_limit) VALUES (:id, 'migration-probe', 'test', 1)",
               {"id": uuid4()}, "uq_users_username", "23505")
        reject("UPDATE users SET daily_job_limit = -1 WHERE id = :id", {"id": user_id}, "ck_users_daily_job_limit_nonnegative", "23514")
        reject("UPDATE users SET username = NULL WHERE id = :id", {"id": user_id}, None, "23502")
        reject("UPDATE debug_jobs SET user_id = :id", {"id": uuid4()}, "fk_debug_jobs_user_id_users", "23503")
        reject("UPDATE agent_steps SET job_id = :id", {"id": uuid4()}, "fk_agent_steps_job_id_debug_jobs", "23503")
        for column in ("input_tokens", "output_tokens"):
            reject(f"UPDATE debug_jobs SET {column} = -1", {}, f"ck_debug_jobs_{column}_nonnegative", "23514")
        reject("UPDATE agent_steps SET step_number = 0", {}, "ck_agent_steps_step_number_positive", "23514")
        reject("UPDATE agent_steps SET duration_ms = -1", {}, "ck_agent_steps_duration_ms_nonnegative", "23514")
        reject("UPDATE agent_steps SET tool_input = NULL", {}, None, "23502")
        reject("INSERT INTO agent_steps (id, job_id, step_number, tool_name, tool_input) VALUES (:id, :job, 1, 'read_file', '{}')",
               {"id": uuid4(), "job": job_id}, "uq_agent_steps_job_id_step_number", "23505")
        # PostgreSQL versions may classify RESTRICT as restrict_violation or
        # foreign_key_violation; both must identify the expected constraint.
        reject("DELETE FROM users WHERE id = :id", {"id": user_id}, "fk_debug_jobs_user_id_users", ("23001", "23503"))
        reject("DELETE FROM debug_jobs WHERE id = :id", {"id": job_id}, "fk_agent_steps_job_id_debug_jobs", ("23001", "23503"))
        for table, column in (("users", "role"), ("debug_jobs", "status"), ("agent_steps", "status")):
            with pytest.raises(DataError) as error:
                with session.begin_nested():
                    session.execute(text(f"UPDATE {table} SET {column} = 'INVALID'"))
            assert error.value.orig.sqlstate == "22P02"

        for status in (JobStatus.PENDING, JobStatus.RUNNING):
            job.status = status
            session.flush()
            reject("INSERT INTO debug_jobs (id, user_id, repository_url, branch, issue_description) VALUES (:id, :user, 'https://github.com/example/repo', 'main', 'probe')",
                   {"id": uuid4(), "user": user_id}, "uq_debug_jobs_active_user", "23505")
        job.status = JobStatus.COMPLETED
        session.flush()
        next_job = DebugJob(user=user, repository_url="https://github.com/example/repo", branch="main", issue_description="next")
        session.add(next_job)
        session.flush()
        assert next_job.status == JobStatus.PENDING
        user.is_active = False
        step.status = AgentStepStatus.COMPLETED
        step.tool_output = {"success": True, "output": "example"}
        step.duration_ms = 5
        session.flush()
        session.expire_all()
        assert len(session.get(User, user_id).jobs) == 2
        assert session.get(AgentStep, step_id).tool_output["success"] is True


def test_postgres_migration_roundtrip():
    settings = get_test_database_settings()
    engine = create_database_engine(settings, direct=True)
    config = Config(str(ROOT_DIR / "backend" / "alembic.ini"))
    try:
        with engine.connect() as connection:
            require_empty_target(connection)
            connection.rollback()
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            verify_schema(connection)
            connection.rollback()
            command.check(config)
            connection.rollback()
            transaction = connection.begin()
            try:
                verify_constraints_and_relationships(connection)
            finally:
                if transaction.is_active:
                    transaction.rollback()
            command.downgrade(config, "base")
            inspector = inspect(connection)
            assert not (set(inspector.get_table_names()) & TABLES)
            assert not ({item["name"] for item in inspector.get_enums()} & ENUMS)
            connection.rollback()
            command.upgrade(config, "head")
            verify_schema(connection)
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
            connection.rollback()
            command.check(config)
            connection.rollback()
    finally:
        engine.dispose()
