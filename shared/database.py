"""Shared engine and session factories for the backend and future worker."""

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, URL
from sqlalchemy.orm import Session, sessionmaker

from shared.config import IntegrationSettings, Settings, get_settings


def direct_database_url(url: URL) -> URL:
    """Neon direct and pooled URLs differ only by the endpoint's -pooler suffix."""
    host = url.host or ""
    if host.endswith(".neon.tech"):
        endpoint, suffix = host.split(".", 1)
        if endpoint.endswith("-pooler"):
            return url.set(host=f"{endpoint.removesuffix('-pooler')}.{suffix}")
    return url


def get_test_database_settings() -> IntegrationSettings:
    """Fail closed before any destructive tests if test/development targets match."""
    settings = IntegrationSettings()
    development = get_settings()
    urls = [direct_database_url(item.sqlalchemy_url) for item in (settings, development)]
    # Alternative libpq routing parameters could bypass the hostname comparison.
    for url in urls:
        if set(url.query) - {"sslmode", "channel_binding", "connect_timeout"}:
            raise ValueError("Migration tests require URLs with only TLS and timeout query parameters")
    targets = [(url.host.lower(), url.port or 5432, url.database) for url in urls]
    if targets[0] == targets[1]:
        raise ValueError("TEST_DATABASE_URL must target a separate database or Neon branch")
    return settings


def create_database_engine(settings: Settings, *, direct: bool = False) -> Engine:
    return create_engine(
        direct_database_url(settings.sqlalchemy_url) if direct else settings.sqlalchemy_url,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=0,
        pool_timeout=5,
        connect_args={"connect_timeout": 5},
        hide_parameters=True,
    )


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create independent sessions bound to a component's engine.

    For writes, use ``with factory.begin() as session``: SQLAlchemy commits on
    success, rolls back on failure, and closes the session on exit. For reads,
    use ``with factory() as session``; closing ends any open transaction.
    Never share a session between concurrent requests, threads, or tasks.
    """
    return sessionmaker(bind=engine, expire_on_commit=False)
