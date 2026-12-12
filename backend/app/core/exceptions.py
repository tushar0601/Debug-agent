"""Safe HTTP validation failures without reflecting credential-bearing input."""

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError


def server_error(error: Exception) -> JSONResponse:
    if isinstance(error, (OperationalError, InterfaceError, TimeoutError)):
        return JSONResponse({"detail": "Database unavailable"}, status_code=503)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


async def request_validation_error_handler(request: Request, error: RequestValidationError) -> JSONResponse:
    # Do not serialize error.body, input, context, or attacker-controlled keys.
    return JSONResponse(status_code=422, content={"detail": "Invalid request"})
