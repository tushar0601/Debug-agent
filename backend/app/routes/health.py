"""Minimal API liveness check."""

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """Report that the API is running without checking external services."""
    return {"status": "ok"}


@router.get("/health/db", responses={503: {"description": "Database unavailable"}})
def database_health(request: Request) -> dict[str, str]:
    """Check database connectivity without returning database error details."""
    try:
        with request.app.state.database_engine.connect() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '5s'"))
            result = connection.execute(text("SELECT 1")).scalar_one()
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Database unavailable") from None
    if result != 1:
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"status": "ok", "database": "connected"}
