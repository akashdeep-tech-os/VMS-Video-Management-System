import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import cache
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_bearer_credentials, get_current_user
from app.core.security import create_access_token, decode_token, verify_password
from app.models.user import User
from app.schemas.user import LoginRequest, TokenResponse, UserRead

router = APIRouter(prefix="/auth", tags=["auth"])

# Failed-attempt budget per (IP, username) before requests are rejected.
LOGIN_RATE_LIMIT = 5
LOGIN_RATE_WINDOW_SECONDS = 60.0


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)) -> TokenResponse:
    ip = request.client.host if request.client else "-"
    rate_key = cache.key_login_rate(f"{ip}|{payload.username.lower()}")
    attempts = await cache.incr_with_ttl(rate_key, LOGIN_RATE_WINDOW_SECONDS)
    if attempts > LOGIN_RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts, try again in a minute",
        )

    user = db.scalar(select(User).where(User.username == payload.username))
    # PBKDF2 is CPU-heavy: keep it off the event loop.
    password_ok = user is not None and await asyncio.to_thread(
        verify_password, payload.password, user.password_hash
    )
    if not password_ok or user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    if not user.active:
        raise HTTPException(status_code=403, detail="Account is disabled")

    await cache.delete(rate_key)  # successful login resets the window

    token = create_access_token(user_id=user.id, username=user.username, role=user.role)
    return TokenResponse(
        token=token,
        expires_in_seconds=settings.auth_token_ttl_seconds,
        id=user.id,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
    )


@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials | None = Depends(get_bearer_credentials),
) -> dict:
    """Revoke the presented token (idempotent; safe to call when logged out)."""
    if credentials is not None and credentials.credentials:
        claims = decode_token(credentials.credentials)
        jti = claims.get("jti") if claims else None
        exp = claims.get("exp") if claims else None
        if jti and isinstance(exp, int):
            await cache.revoke_token(jti, exp)
    return {"status": "logged out"}


@router.get("/me", response_model=UserRead)
async def me(user: User = Depends(get_current_user)) -> User:
    return user
