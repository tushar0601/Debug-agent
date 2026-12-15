"""Apply the current lifespan's CORS policy before processing write requests."""

import logging

from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from backend.app.core.exceptions import server_error

logger = logging.getLogger(__name__)


class RequestSecurity:
    def __init__(self, app: ASGIApp):
        self.app = app
        self.cors = None
        self.settings = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        settings = scope["app"].state.settings
        if self.settings is not settings:
            # Settings become available at lifespan startup, after middleware construction.
            self.cors = CORSMiddleware(
                self.dispatch, allow_origins=settings.allowed_origins,
                allow_credentials=True, allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
                allow_headers=["Content-Type", "Accept"], expose_headers=["Retry-After", "Content-Disposition"],
            )
            self.settings = settings
        await self.cors(scope, receive, send)

    async def dispatch(self, scope: Scope, receive: Receive, send: Send):
        state = scope["app"].state
        headers = Headers(scope=scope)
        if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
            origins = headers.getlist("origin")
            if len(origins) != 1 or origins[0] not in state.settings.allowed_origins:
                return await JSONResponse({"detail": "Origin not allowed"}, 403)(scope, receive, send)

            path = get_route_path(scope)
            login = scope["method"] == "POST" and path == "/api/v1/auth/login"
            if login:
                address = scope["client"][0] if scope.get("client") else "unknown"
                wait = state.login_limiter.retry_after(address)
                if wait:
                    response = JSONResponse({"detail": "Too many login attempts"}, 429,
                                            headers={"Retry-After": str(wait)})
                    return await response(scope, receive, send)
            if login or path in {"/api/v1/users", "/api/v1/jobs"} or scope["method"] == "PATCH":
                types = headers.getlist("content-type")
                if len(types) != 1 or types[0].split(";", 1)[0].strip().lower() != "application/json":
                    return await JSONResponse({"detail": "Expected application/json"}, 400)(scope, receive, send)

        started = False

        async def track_start(message: Message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, track_start)
        except Exception as error:
            # Raw exception text and tracebacks can include credentials or SQL.
            response = server_error(error)
            logger.error("Request failed with HTTP %d", response.status_code)
            if started:
                raise RuntimeError("Request failed after response started") from None
            await response(scope, receive, send)
