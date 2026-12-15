"""Request-scoped sessions and current-account authentication."""

from collections.abc import Iterator
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from backend.app.core.security import AccessTokenClaims, InvalidAccessToken, decode_access_token
from backend.app.services.auth_service import account_is_available
from shared.config import BackendSettings
from shared.enums import UserRole
from shared.models import User
from shared.repositories.agent_step_repository import AgentStepRepository
from shared.repositories.job_repository import JobRepository
from shared.repositories.user_repository import UserRepository


def get_auth_settings(request: Request) -> BackendSettings:
    return request.app.state.settings


def get_session(request: Request) -> Iterator[Session]:
    # Closing also ends any read transaction. Later write services own commits.
    with request.app.state.session_factory() as session:
        yield session


def get_user_repository(session: Session = Depends(get_session)) -> UserRepository:
    return UserRepository(session)


def get_job_repository(session: Session = Depends(get_session)) -> JobRepository:
    return JobRepository(session)


def get_agent_step_repository(session: Session = Depends(get_session)) -> AgentStepRepository:
    return AgentStepRepository(session)


def get_token_claims(request: Request, settings: BackendSettings = Depends(get_auth_settings)) -> AccessTokenClaims:
    token = request.cookies.get(settings.auth_cookie_name)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        return decode_access_token(token, settings)
    except InvalidAccessToken:
        raise HTTPException(status_code=401, detail="Not authenticated") from None


def get_current_user(claims: AccessTokenClaims = Depends(get_token_claims),
                     repository: UserRepository = Depends(get_user_repository)) -> User:
    # A fresh request-scoped session rechecks the current database account.
    user = repository.get_by_id(claims.sub)
    if not account_is_available(user):
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def owner_filter(user: User = Depends(get_current_user),
                 claims: AccessTokenClaims = Depends(get_token_claims)) -> UUID | None:
    """Only verified administrators may read jobs across accounts."""
    if user.role == claims.role == UserRole.ADMIN:
        return None
    return user.id


def require_admin(user: User = Depends(get_current_user),
                  claims: AccessTokenClaims = Depends(get_token_claims)) -> User:
    """Require current and token ADMIN roles; FastAPI caches shared dependencies.

    Demotion removes access immediately. Promotion requires a new login so a
    previously issued USER token cannot acquire administrator privileges.
    Authentication/account failures remain 401 from get_current_user.
    """
    if user.role != UserRole.ADMIN or claims.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user
