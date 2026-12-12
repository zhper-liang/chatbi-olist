"""Authentication endpoints: register (locked to analyst), login, refresh, logout, me."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AuthenticationError, ConflictError
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.models import User
from app.repositories.auth import AuthRepository
from app.schemas.auth import (
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserOut,
)

router = APIRouter(prefix="/api", tags=["auth"])


async def _issue_token_pair(user: User, repo: AuthRepository) -> TokenResponse:
    settings = get_settings()
    access_token = create_access_token(
        user_id=user.id,
        username=user.username,
        role=user.role,
        seller_id=user.seller_id,
    )
    refresh_raw, refresh_hash, expires_at = create_refresh_token(user_id=user.id)
    await repo.create_refresh_token(
        user_id=user.id,
        token_hash=refresh_hash,
        expires_at=expires_at,
    )
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_raw,
        expires_in=settings.access_token_expire_minutes * 60,
        user=UserOut.model_validate(user),
    )


@router.post("/auth/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    repo = AuthRepository(db)
    existing = await repo.get_user_by_username(body.username)
    if existing is not None:
        raise ConflictError(f"Username '{body.username}' already exists")

    # Public registration strictly locks role to 'analyst' and seller_id to None
    user = await repo.create_user(
        username=body.username,
        password_hash=hash_password(body.password),
        role="analyst",
        seller_id=None,
    )
    tokens = await _issue_token_pair(user, repo)
    await db.commit()
    return tokens


@router.post("/auth/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    repo = AuthRepository(db)
    user = await repo.get_user_by_username(body.username)
    if user is None or not verify_password(body.password, user.password_hash):
        raise AuthenticationError("Invalid username or password")

    tokens = await _issue_token_pair(user, repo)
    await db.commit()
    return tokens


@router.post("/auth/refresh", response_model=TokenResponse)
async def refresh(
    body: RefreshRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    payload = decode_token(body.refresh_token, expected_type="refresh")
    user_id = int(payload["sub"])
    token_hash = hash_token(body.refresh_token)

    repo = AuthRepository(db)
    rt = await repo.get_refresh_token_for_update(token_hash)
    now = datetime.now(UTC)
    if rt is None or rt.revoked or rt.expires_at <= now or rt.user_id != user_id:
        raise AuthenticationError("Refresh token is invalid, expired, or revoked")

    user = await repo.get_user_by_id(user_id)
    if user is None:
        raise AuthenticationError("User no longer exists")

    # Rotate refresh token atomically under row lock
    rt.revoked = True
    tokens = await _issue_token_pair(user, repo)
    await db.commit()
    return tokens


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    body: LogoutRequest,
    db: AsyncSession = Depends(get_db),
) -> None:
    repo = AuthRepository(db)
    await repo.revoke_refresh_token(hash_token(body.refresh_token))
    await db.commit()


@router.get("/me", response_model=UserOut)
async def get_me(current_user: User = Depends(get_current_user)) -> UserOut:
    return UserOut.model_validate(current_user)
