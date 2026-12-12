"""Cookie-based login, current account and idempotent logout."""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Response

from backend.app.core.dependencies import get_auth_settings, get_current_user, get_user_repository
from backend.app.core.security import create_access_token
from backend.app.schemas.auth import LoginRequest, UserResponse
from backend.app.services.auth_service import AuthenticationError, authenticate_user
from shared.config import BackendSettings
from shared.models import User
from shared.repositories.user_repository import UserRepository

router = APIRouter(prefix="/auth", tags=["authentication"])


@router.post("/login", response_model=UserResponse)
def login(body: LoginRequest, response: Response,
          repository: UserRepository = Depends(get_user_repository),
          settings: BackendSettings = Depends(get_auth_settings)) -> UserResponse:
    try:
        user = authenticate_user(repository, body.username, body.password.get_secret_value())
    except AuthenticationError:
        raise HTTPException(status_code=401, detail="Invalid credentials or account unavailable") from None
    token = create_access_token(user.id, user.role, settings)
    lifetime = settings.jwt_access_token_expire_minutes * 60
    response.set_cookie(
        key=settings.auth_cookie_name, value=token, max_age=lifetime,
        expires=datetime.now(UTC) + timedelta(seconds=lifetime),
        path=settings.auth_cookie_path, secure=settings.auth_cookie_secure,
        httponly=True, samesite=settings.auth_cookie_samesite,
    )
    response.headers["Cache-Control"] = "no-store"
    return UserResponse.model_validate(user)


@router.get("/me", response_model=UserResponse)
def me(response: Response, user: User = Depends(get_current_user)) -> UserResponse:
    response.headers["Cache-Control"] = "no-store"
    return UserResponse.model_validate(user)


@router.post("/logout", status_code=204)
def logout(settings: BackendSettings = Depends(get_auth_settings)) -> Response:
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        key=settings.auth_cookie_name, path=settings.auth_cookie_path,
        secure=settings.auth_cookie_secure, httponly=True,
        samesite=settings.auth_cookie_samesite,
    )
    return response
