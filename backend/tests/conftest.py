"""Keep unit tests independent of local credentials and external databases."""

import pytest


@pytest.fixture(autouse=True)
def isolated_database_url(monkeypatch, request):
    if request.node.get_closest_marker("integration"):
        return
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://test_user:test_password@localhost/test_db"
        "?sslmode=require&channel_binding=require",
    )


def pytest_addoption(parser):
    parser.addoption("--run-db-tests", action="store_true", default=False,
                     help="Run destructive migrations on the separate TEST_DATABASE_URL target")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-db-tests"):
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="requires --run-db-tests and a disposable test database"))
