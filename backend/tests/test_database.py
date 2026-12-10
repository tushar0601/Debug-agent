"""Session lifecycle tests on an isolated database, without Neon credentials."""

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from shared.database import create_session_factory


@pytest.fixture
def session_factory():
    # This table only tests transactions, not PostgreSQL-specific model behavior.
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE transaction_probe (id INTEGER PRIMARY KEY)"))
    yield create_session_factory(engine)
    engine.dispose()


def test_successful_transaction_commits_and_closes(session_factory, monkeypatch):
    closed = []
    original_close = Session.close

    def tracked_close(session):
        closed.append(session)
        original_close(session)

    monkeypatch.setattr(Session, "close", tracked_close)
    with session_factory.begin() as session:
        session.execute(text("INSERT INTO transaction_probe VALUES (1)"))
    assert session in closed
    assert not session.in_transaction()
    with session_factory() as reader:
        assert reader.scalar(text("SELECT count(*) FROM transaction_probe")) == 1


def test_failed_transaction_rolls_back_and_closes(session_factory, monkeypatch):
    closed = []
    original_close = Session.close

    def tracked_close(session):
        closed.append(session)
        original_close(session)

    monkeypatch.setattr(Session, "close", tracked_close)
    with pytest.raises(RuntimeError, match="abort"):
        with session_factory.begin() as session:
            session.execute(text("INSERT INTO transaction_probe VALUES (1)"))
            raise RuntimeError("abort")
    assert session in closed
    assert not session.in_transaction()
    with session_factory() as reader:
        assert reader.scalar(text("SELECT count(*) FROM transaction_probe")) == 0


def test_plain_session_does_not_implicitly_commit(session_factory):
    with session_factory() as session:
        session.execute(text("INSERT INTO transaction_probe VALUES (1)"))
    with session_factory() as reader:
        assert reader.scalar(text("SELECT count(*) FROM transaction_probe")) == 0


def test_factory_produces_independent_sessions(session_factory):
    with session_factory() as first, session_factory() as second:
        assert first is not second
        assert first.identity_map is not second.identity_map
        assert first.expire_on_commit is False
