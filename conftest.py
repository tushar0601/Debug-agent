"""Shared opt-in gate for backend and worker database tests."""

import pytest


def pytest_addoption(parser):
    parser.addoption("--run-db-tests", action="store_true", default=False,
                     help="Run isolated PostgreSQL tests, including destructive migrations if selected")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--run-db-tests"):
        for item in items:
            if "integration" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="requires --run-db-tests and a disposable test database"))
