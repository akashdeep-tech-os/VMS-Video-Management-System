"""Shared Redis connection with fail-open semantics.

One async pool for the whole application (created/destroyed in the FastAPI
lifespan). Every consumer must treat Redis as optional:

* ``REDIS_ENABLED=false`` -> no client, callers fall back to in-process logic
* unreachable / erroring  -> short cool-down, callers fall back for a while
* cache errors never propagate to request handlers

Multi-worker deployments rely on this for coherent status caches, the
playback registry and auth revocation; single-worker dev setups can run
without Redis entirely.
"""

import logging
import time

from redis.asyncio import Redis

from app.core.config import settings

logger = logging.getLogger(__name__)

_client: Redis | None = None
_fail_count = 0
_fail_until = 0.0  # monotonic time until which cache ops are skipped

_MAX_FAILS_BEFORE_COOLDOWN = 3
_COOLDOWN_SECONDS = 10.0


def _record_success() -> None:
    global _fail_count
    _fail_count = 0


def _record_failure(exc: Exception) -> None:
    global _fail_count, _fail_until
    _fail_count += 1
    if _fail_count >= _MAX_FAILS_BEFORE_COOLDOWN:
        _fail_until = time.monotonic() + _COOLDOWN_SECONDS
        logger.warning(
            "Redis failing (%s); bypassing cache for %.0fs",
            exc, _COOLDOWN_SECONDS,
        )


def _cooling_down() -> bool:
    return time.monotonic() < _fail_until


def get_client() -> Redis | None:
    """Return the shared client, or None when disabled/cooling down."""
    if not settings.redis_enabled or _client is None:
        return None
    if _cooling_down():
        return None
    return _client


async def init_redis() -> None:
    """Create the pool and verify connectivity (never raises).

    The client is kept even when the initial ping fails: redis-py connects
    lazily per command, so a Redis that comes up a few seconds later (Docker
    startup ordering) is picked up automatically.
    """
    global _client
    if not settings.redis_enabled:
        logger.info("Redis disabled (REDIS_ENABLED=false); using in-process fallbacks")
        return
    try:
        _client = Redis.from_url(
            settings.redis_url,
            # Headroom above the 32 concurrent per-camera status lookups that
            # can fire at once (one probe per camera); 20 was exhausted during
            # startup and tripped the fail-open path.
            max_connections=64,
            socket_timeout=0.5,
            socket_connect_timeout=0.5,
            decode_responses=True,
        )
    except Exception as exc:  # pragma: no cover - from_url is lazy, rarely raises
        _client = None
        logger.warning("Redis client creation failed (%s); running fail-open", exc)
        return
    try:
        await _client.ping()
        _record_success()
        # Never log credentials: strip anything before the last '@'.
        target = settings.redis_url.rsplit("@", 1)[-1]
        logger.info("Redis connected (%s)", target)
    except Exception as exc:
        # Keep the client: operations retry once Redis is actually up.
        logger.warning(
            "Redis not reachable yet (%s); will connect on demand", exc
        )


async def close_redis() -> None:
    global _client
    if _client is None:
        return
    try:
        await _client.aclose()
    except Exception as exc:  # pragma: no cover - shutdown path
        logger.debug("Redis close failed: %s", exc)
    _client = None


async def ping() -> bool:
    """Health probe used by /health; never raises."""
    client = get_client()
    if client is None:
        return False
    try:
        await client.ping()
        _record_success()
        return True
    except Exception as exc:
        _record_failure(exc)
        return False
