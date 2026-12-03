"""FastAPI dependencies for authenticating and role-gating requests."""

from datetime import datetime

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core import cache
from app.core.config import settings
from app.core.database import get_db
from app.core.rbac import ROLE_ADMIN
from app.core.security import decode_token
from app.models.user import User
from app.schemas.user import UserRead

_bearer = HTTPBearer(auto_error=False)


def get_bearer_credentials(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> HTTPAuthorizationCredentials | None:
    """Raw bearer credentials (used by logout to revoke the presented token)."""
    return credentials


def _user_from_dict(data: dict) -> User:
    """Rebuild a User from its cached JSON (password_hash is never cached)."""
    user = User()
    user.id = data["id"]
    user.username = data["username"]
    user.role = data["role"]
    user.active = data["active"]
    user.base_rights = data.get("base_rights") or []
    user.channel_rights = data.get("channel_rights") or {}
    created = data.get("created_at")
    updated = data.get("updated_at")
    if created:
        user.created_at = datetime.fromisoformat(created)
    if updated:
        user.updated_at = datetime.fromisoformat(updated)
    return user


async def _load_user(db: Session, user_id: int) -> User | None:
    """User record from the shared cache (60 s), falling back to the DB."""
    data = await cache.get_json(cache.key_user(user_id))
    if data is not None:
        return _user_from_dict(data)
    user = db.get(User, user_id)
    if user is None:
        return None
    await cache.set_json(
        cache.key_user(user_id),
        UserRead.model_validate(user).model_dump(mode="json"),
        settings.cache_user_ttl,
    )
    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")

    claims = decode_token(credentials.credentials)
    if claims is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    jti = claims.get("jti")
    if jti and await cache.is_token_revoked(jti):
        raise HTTPException(status_code=401, detail="Session has been revoked")

    user_id = claims.get("uid")
    if not isinstance(user_id, int):
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    cutoff = await cache.get_user_cutoff(user_id)
    if cutoff is not None and claims.get("iat", 0) < cutoff:
        raise HTTPException(status_code=401, detail="Session has been revoked")

    user = await _load_user(db, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Account no longer exists")
    if not user.active:
        raise HTTPException(status_code=403, detail="Account is disabled")
    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Administrator role required")
    return user


def ensure_self_or_admin(user: User, user_id: int) -> None:
    """Allow reading your own data; everything else needs the Admin role."""
    if user.id != user_id and user.role != ROLE_ADMIN:
        raise HTTPException(status_code=403, detail="Administrator role required")
