"""Thin cache API over Redis: JSON values, key naming, single-flight locks.

Fail-open contract (every function):
* Redis disabled / cooling down / erroring -> behave as a cache miss or a
  no-op; the caller's original computation path always still runs.
* Callers must never cache ``None`` (it is the miss sentinel).

Key namespace: everything lives under ``vms:`` so monitoring and FLUSHDB
audits stay predictable.
"""

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from app.core import redis as redis_conn
from app.core.config import settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

# --------------------------------------------------------------------------- #
# Key naming (single source of truth)
# --------------------------------------------------------------------------- #
def key_status(camera_id: int) -> str:
    return f"vms:status:cam:{camera_id}"


KEY_MTX_PATHS = "vms:mtx:paths"
KEY_SYS_STATS = "vms:sys:stats"
KEY_SYS_HEALTH = "vms:sys:health"
KEY_CAMERAS_LIST = "vms:cache:cameras:list"
KEY_PLAYBACK = "vms:playback:active"


def key_dashboard(name: str) -> str:
    return f"vms:cache:dashboard:{name}"


async def invalidate_camera_caches(camera_id: int | None = None) -> None:
    """Drop every response cache a camera mutation can affect."""
    keys = [
        KEY_CAMERAS_LIST,
        key_dashboard("stats"),
        key_dashboard("summary"),
        key_dashboard("camera-stats"),
    ]
    if camera_id is not None:
        keys.append(key_status(camera_id))
    await delete(*keys)


def key_user(user_id: int) -> str:
    return f"vms:user:{user_id}"


def key_token_revoked(jti: str) -> str:
    return f"vms:auth:revoked:{jti}"


def key_user_cutoff(user_id: int) -> str:
    return f"vms:auth:cut:{user_id}"


def key_login_rate(identifier: str) -> str:
    return f"vms:rl:login:{identifier}"


def key_lock(name: str) -> str:
    return f"vms:lock:{name}"


# --------------------------------------------------------------------------- #
# Primitive ops
# --------------------------------------------------------------------------- #
async def get_json(key: str) -> Any | None:
    """Return the cached value, or None on miss *or* any Redis error."""
    client = redis_conn.get_client()
    if client is None:
        return None
    try:
        raw = await client.get(key)
        redis_conn._record_success()
        if raw is None:
            return None
        return json.loads(raw)
    except Exception as exc:
        redis_conn._record_failure(exc)
        logger.debug("cache get failed for %s: %s", key, exc)
        return None


async def set_json(key: str, value: Any, ttl: float) -> None:
    """Store a JSON value with a TTL; errors are swallowed (TTL is the net)."""
    client = redis_conn.get_client()
    if client is None:
        return
    try:
        await client.set(key, json.dumps(value), px=int(ttl * 1000))
        redis_conn._record_success()
    except Exception as exc:
        redis_conn._record_failure(exc)
        logger.debug("cache set failed for %s: %s", key, exc)


async def delete(*keys: str) -> None:
    """Delete keys; errors are swallowed (TTL is the safety net)."""
    if not keys:
        return
    client = redis_conn.get_client()
    if client is None:
        return
    try:
        await client.delete(*keys)
        redis_conn._record_success()
    except Exception as exc:
        redis_conn._record_failure(exc)
        logger.debug("cache delete failed: %s", exc)


async def incr_with_ttl(key: str, ttl: float) -> int:
    """Fixed-window counter; returns 0 when Redis is unavailable.

    The window starts at the first increment (SET NX EX + INCR in one
    pipeline), so no EXPIRE NX (Redis >= 7.0) dependency.
    """
    client = redis_conn.get_client()
    if client is None:
        return 0
    try:
        pipe = client.pipeline()
        pipe.set(key, 0, nx=True, ex=int(ttl))
        pipe.incr(key)
        results = await pipe.execute()
        redis_conn._record_success()
        return int(results[1])
    except Exception as exc:
        redis_conn._record_failure(exc)
        logger.debug("incr failed for %s: %s", key, exc)
        return 0


# --------------------------------------------------------------------------- #
# Auth helpers (revocation / rate limiting)
# --------------------------------------------------------------------------- #
async def revoke_token(jti: str, expires_at: int) -> None:
    """Blacklist one token until its natural expiry."""
    ttl = max(1, expires_at - int(time.time()))
    await set_json(key_token_revoked(jti), 1, ttl)


async def is_token_revoked(jti: str) -> bool:
    return await get_json(key_token_revoked(jti)) is not None


async def set_user_cutoff(user_id: int) -> None:
    """Reject every token issued before now (password/role change)."""
    await set_json(
        key_user_cutoff(user_id),
        int(time.time()),
        float(settings.auth_token_ttl_seconds),
    )


async def get_user_cutoff(user_id: int) -> int | None:
    value = await get_json(key_user_cutoff(user_id))
    return int(value) if value is not None else None


# --------------------------------------------------------------------------- #
# Distributed lock (SET NX PX + Lua compare-and-delete release)
# --------------------------------------------------------------------------- #
_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


async def _acquire_lock(client: Any, lock_key: str, ttl_ms: int) -> str | None:
    """SET NX PX. Returns the token on success; None on contention.

    On any Redis error returns the token anyway (fail-open: proceed without
    exclusion rather than failing the request — cache writes are best-effort
    in that state anyway).
    """
    token = uuid.uuid4().hex
    try:
        ok = await client.set(lock_key, token, nx=True, px=ttl_ms)
    except Exception as exc:
        redis_conn._record_failure(exc)
        logger.debug("lock acquire failed for %s: %s", lock_key, exc)
        return token
    redis_conn._record_success()
    return token if ok else None


async def _release_lock(client: Any, lock_key: str, token: str) -> None:
    try:
        await client.eval(_RELEASE_LUA, 1, lock_key, token)
    except Exception as exc:
        logger.debug("lock release failed for %s: %s", lock_key, exc)


@asynccontextmanager
async def lock(name: str, *, ttl_ms: int = 10_000, wait_ms: int = 10_000):
    """Cross-worker exclusive section.

    Yields True when the lock was acquired (or Redis is unavailable —
    fail-open to no locking so single-process setups never deadlock).
    Raises TimeoutError when another worker holds it past ``wait_ms``.
    """
    client = redis_conn.get_client()
    if client is None:
        yield True
        return

    lock_key = key_lock(name)
    deadline = time.monotonic() + wait_ms / 1000
    token = await _acquire_lock(client, lock_key, ttl_ms)
    while token is None and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        token = await _acquire_lock(client, lock_key, ttl_ms)
    if token is None:
        raise TimeoutError(f"lock '{name}' not acquired within {wait_ms}ms")
    try:
        yield True
    finally:
        await _release_lock(client, lock_key, token)


# --------------------------------------------------------------------------- #
# Single-flight get-or-compute
# --------------------------------------------------------------------------- #
async def get_or_compute(
    key: str,
    factory: Callable[[], Awaitable[T]],
    *,
    ttl: float,
    lock_name: str | None = None,
    lock_ttl_ms: int = 5_000,
    wait_ms: int = 2_000,
) -> T:
    """Return the cached value or compute it exactly once across workers.

    On any Redis failure the factory simply runs (fail-open, uncached).
    """
    cached = await get_json(key)
    if cached is not None:
        return cached  # type: ignore[no-any-return]

    client = redis_conn.get_client()
    if client is None:
        return await factory()

    lock_key = key_lock(lock_name or key)
    token = await _acquire_lock(client, lock_key, lock_ttl_ms)
    if token is None:
        # Another worker is computing: poll briefly for its result.
        deadline = time.monotonic() + wait_ms / 1000
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            cached = await get_json(key)
            if cached is not None:
                return cached  # type: ignore[no-any-return]
        return await factory()  # waited out; compute uncached rather than fail
    try:
        cached = await get_json(key)  # double-check after acquiring
        if cached is not None:
            return cached  # type: ignore[no-any-return]
        value = await factory()
        await set_json(key, value, ttl)
        return value
    finally:
        await _release_lock(client, lock_key, token)
