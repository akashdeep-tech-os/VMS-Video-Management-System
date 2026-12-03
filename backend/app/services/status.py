"""Camera status service with shared (Redis) caching.

Checking ONVIF reachability means a TCP connect per camera; for 100 cameras
that must happen once per TTL (15 s), not per request. The result is cached
in Redis so all backend workers share one probe per camera, and a per-key
single-flight lock stops a thundering herd of requests from re-probing.

When Redis is unavailable the service falls back to the legacy in-process
cache, so a single-worker dev setup behaves exactly as before.
"""

import asyncio
import logging
import time

from app.core import cache, redis as redis_conn
from app.core.config import settings
from app.models.camera import Camera
from app.schemas.camera import CameraStatus
from app.services import mediamtx
from app.services.onvif import _tcp_reachable

logger = logging.getLogger(__name__)

MAX_CONCURRENT_CHECKS = 20


class CameraStatusService:
    def __init__(self) -> None:
        self._semaphore = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
        # Legacy in-process fallback used only when Redis is unavailable.
        self._local_cache: dict[int, tuple[float, bool]] = {}

    async def _probe(self, camera: Camera) -> bool:
        async with self._semaphore:
            return await asyncio.to_thread(
                _tcp_reachable, camera.ip_address, camera.onvif_port
            )

    async def _check_onvif(self, camera: Camera) -> bool:
        if redis_conn.get_client() is not None:
            reachable = await cache.get_or_compute(
                cache.key_status(camera.id),
                lambda: self._probe(camera),
                ttl=settings.cache_status_ttl,
            )
            return bool(reachable)

        # Redis unavailable: legacy per-process TTL cache.
        ttl = settings.cache_status_ttl
        now = time.monotonic()
        cached = self._local_cache.get(camera.id)
        if cached and now - cached[0] < ttl:
            return cached[1]
        reachable = await self._probe(camera)
        self._local_cache[camera.id] = (time.monotonic(), reachable)
        return reachable

    async def invalidate(self, camera_id: int) -> None:
        """Drop one camera's cached reachability (and the local fallback)."""
        self._local_cache.pop(camera_id, None)
        await cache.delete(cache.key_status(camera_id))

    async def statuses(self, cameras: list[Camera]) -> list[CameraStatus]:
        """Bulk status for all cameras using a single MediaMTX query."""
        publishing = await mediamtx.mediamtx.publishing_paths()

        async def one(camera: Camera) -> CameraStatus:
            if not camera.enabled:
                return CameraStatus(camera_id=camera.id, onvif_reachable=False, stream_publishing=False, state="disabled")
            reachable = await self._check_onvif(camera)
            is_publishing = mediamtx.path_name(camera.id) in publishing
            return CameraStatus(
                camera_id=camera.id,
                onvif_reachable=reachable,
                stream_publishing=is_publishing,
                state="online" if reachable else "offline",
            )

        return await asyncio.gather(*(one(camera) for camera in cameras))

    async def status(self, camera: Camera) -> CameraStatus:
        return (await self.statuses([camera]))[0]


status_service = CameraStatusService()
