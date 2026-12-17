"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from backend.app.api import api_router
from backend.app.core.exceptions import request_validation_error_handler
from backend.app.core.rate_limiter import LoginRateLimiter
from backend.app.middleware.origin import RequestSecurity
from backend.app.scheduler.job_recovery import start_recovery
from backend.app.services.auth_service import get_dummy_password_hash
from shared.config import get_backend_settings
from shared.database import create_database_engine, create_session_factory


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_backend_settings()
    get_dummy_password_hash()
    app.state.settings = settings
    app.state.login_limiter = LoginRateLimiter(
        settings.login_rate_limit_max_attempts, settings.login_rate_limit_window_seconds
    )
    engine = create_database_engine(settings)
    app.state.database_engine = engine
    app.state.session_factory = create_session_factory(engine)
    try:
        scheduler = None
        if not app.state.external_recovery and settings.job_execution_mode == "simulation":
            scheduler = start_recovery(app.state.session_factory, settings)
        app.state.recovery_scheduler = scheduler
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=True)
    finally:
        engine.dispose()


def create_app(*, external_recovery: bool = False) -> FastAPI:
    application = FastAPI(title="DebugAgent", lifespan=lifespan)
    application.state.external_recovery = external_recovery
    application.add_middleware(RequestSecurity)
    application.add_exception_handler(RequestValidationError, request_validation_error_handler)
    application.include_router(api_router)
    return application


def compose_app() -> FastAPI:
    """Compose runs the independent watchdog, including during simulation."""
    return create_app(external_recovery=True)


app = create_app()
