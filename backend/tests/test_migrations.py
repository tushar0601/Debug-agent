"""Offline migration coverage and fail-closed selection of disposable targets."""

from io import StringIO

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from shared.config import IntegrationSettings, ROOT_DIR
from shared.database import direct_database_url, get_test_database_settings


def migration_config():
    return Config(str(ROOT_DIR / "backend" / "alembic.ini"))


def test_offline_upgrade_and_downgrade_include_enums_and_indexes():
    config = migration_config()
    config.output_buffer = StringIO()
    command.upgrade(config, "head", sql=True)
    sql = config.output_buffer.getvalue()
    assert sql.count("CREATE TYPE") == 3
    for name in ("users", "debug_jobs", "agent_steps"):
        assert f"CREATE TABLE {name}" in sql
    assert "CREATE UNIQUE INDEX uq_debug_jobs_active_user" in sql
    config.output_buffer = StringIO()
    command.downgrade(config, "0001:base", sql=True)
    sql = config.output_buffer.getvalue()
    assert sql.index("DROP TABLE agent_steps") < sql.index("DROP TABLE debug_jobs") < sql.index("DROP TABLE users")
    for name in ("agent_step_status", "job_status", "user_role"):
        assert f"DROP TYPE {name}" in sql


def test_test_url_never_falls_back_to_development(monkeypatch):
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        IntegrationSettings(_env_file=None)


def test_same_target_is_rejected_even_with_different_credentials_and_pooling(monkeypatch):
    suffix = "/db?sslmode=require&channel_binding=require"
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@ep-example-pooler.region.neon.tech" + suffix)
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://other:secret@ep-example.region.neon.tech:5432" + suffix)
    with pytest.raises(ValueError, match="separate"):
        get_test_database_settings()


def test_test_url_rejects_connection_routing_overrides(monkeypatch):
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://user:secret@other/db?sslmode=require&channel_binding=require&host=localhost")
    with pytest.raises(ValueError, match="query parameters"):
        get_test_database_settings()


def test_direct_endpoint_conversion_preserves_connection_parameters():
    pooled = make_url("postgresql+psycopg://user:p%40ss@ep-example-pooler.region.neon.tech/db?sslmode=require&channel_binding=require")
    direct = direct_database_url(pooled)
    assert direct.host == "ep-example.region.neon.tech"
    assert direct.password == "p@ss"
    assert direct.query == pooled.query
    assert direct_database_url(direct) == direct
    unrelated = pooled.set(host="example-pooler.internal")
    assert direct_database_url(unrelated) == unrelated
