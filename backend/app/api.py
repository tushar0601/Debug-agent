"""Central registration for versioned API routes."""

from fastapi import APIRouter

from backend.app.routes.health import router as health_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health_router)
