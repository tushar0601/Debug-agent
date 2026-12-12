"""Admin-only account management."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from backend.app.core.dependencies import get_user_repository, require_admin
from backend.app.schemas.auth import UserResponse
from backend.app.schemas.users import CreateUser, UpdateUser, UserPage
from backend.app.services import user_service
from shared.repositories.user_repository import DuplicateUsernameError, UserRepository

router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(require_admin)])
Repository = Annotated[UserRepository, Depends(get_user_repository)]


@router.post("", status_code=201, response_model=UserResponse)
def create_user(body: CreateUser, repository: Repository) -> UserResponse:
    try:
        return user_service.create_user(repository, body)
    except DuplicateUsernameError:
        raise HTTPException(409, "Username already exists") from None


@router.get("", response_model=UserPage)
def list_users(
    repository: Repository,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=9_223_372_036_854_775_807),
) -> UserPage:
    return user_service.list_users(repository, limit, offset)


@router.get("/{id}", response_model=UserResponse)
def get_user(id: UUID, repository: Repository) -> UserResponse:
    try:
        return UserResponse.model_validate(user_service.get_user(repository, id))
    except user_service.UserNotFoundError:
        raise HTTPException(404, "User not found") from None


@router.patch("/{id}", response_model=UserResponse)
def update_user(id: UUID, body: UpdateUser, repository: Repository) -> UserResponse:
    try:
        return user_service.update_user(repository, id, body)
    except user_service.UserNotFoundError:
        raise HTTPException(404, "User not found") from None
    except user_service.ProtectedAdministratorError:
        raise HTTPException(403, "Cannot disable an administrator or change its expiry") from None
