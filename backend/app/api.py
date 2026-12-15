"""Central registration for versioned API routes."""

from fastapi import APIRouter

from backend.app.routes.agent_steps import router as agent_steps_router
from backend.app.routes.health import router as health_router
from backend.app.routes.auth import router as auth_router
from backend.app.routes.jobs import router as jobs_router
from backend.app.routes.users import router as users_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health_router)
api_router.include_router(auth_router)
api_router.include_router(users_router)
api_router.include_router(jobs_router)
api_router.include_router(agent_steps_router)
