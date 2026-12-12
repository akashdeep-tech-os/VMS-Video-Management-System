"""MediaMTX control API client.

Only the endpoints needed for camera management are used (v1.19.3 API):
- POST   /v3/config/paths/replace/{name}  register or update an RTSP source
- DELETE /v3/config/paths/delete/{name}  remove a path
- GET    /v3/paths/list                  list paths + publishing state

The browser talks to MediaMTX directly (WHEP); this service never touches
video, it only manages stream paths.
"""

import logging

import httpx

from app.core import cache
from app.core.config import settings

logger = logging.getLogger(__name__)

PATH_PREFIX = "cam"


def path_name(camera_id: int) -> str:
    return f"{PATH_PREFIX}_{camera_id}"


def sub_path_name(camera_id: int) -> str:
    return f"{PATH_PREFIX}_{camera_id}_sub"


def mobile_path_name(camera_id: int) -> str:
    return f"{PATH_PREFIX}_{camera_id}_mob"


def webrtc_url(camera_id: int) -> str:
    return f"{settings.mediamtx_webrtc_url.rstrip('/')}/{path_name(camera_id)}/whep"


def sub_webrtc_url(camera_id: int) -> str:
    return f"{settings.mediamtx_webrtc_url.rstrip('/')}/{sub_path_name(camera_id)}/whep"


def mobile_webrtc_url(camera_id: int) -> str:
    return f"{settings.mediamtx_webrtc_url.rstrip('/')}/{mobile_path_name(camera_id)}/whep"


class MediaMTXClient:
    def __init__(self) -> None:
        self._client = httpx.AsyncClient(base_url=settings.mediamtx_api_url, timeout=5.0)
        # Last good mapping: stale fallback when both Redis and MediaMTX fail.
        self._last_good: dict[str, dict] = {}

    async def close(self) -> None:
        await self._client.aclose()

    async def _invalidate(self) -> None:
        """Drop the shared cache so every worker re-fetches on next read."""
        await cache.delete(cache.KEY_MTX_PATHS)

    async def _list_paths(self) -> dict[str, dict]:
        """Shared (Redis) cache of name -> raw path info, refreshed every ~10 s."""
        cached = await cache.get_json(cache.KEY_MTX_PATHS)
        if cached is not None:
            self._last_good = cached
            return cached  # type: ignore[no-any-return]

        async def fetch() -> dict[str, dict]:
            response = await self._client.get("/v3/paths/list")
            response.raise_for_status()
            items = response.json().get("items", [])
            return {item.get("name"): item for item in items if item.get("name")}

        try:
            mapping = await cache.get_or_compute(
                cache.KEY_MTX_PATHS, fetch, ttl=settings.cache_mediamtx_ttl
            )
        except httpx.HTTPError as exc:
            logger.warning("MediaMTX paths list failed: %s", exc)
            return self._last_good
        self._last_good = mapping
        return mapping  # type: ignore[no-any-return]

    @staticmethod
    def _is_publishing(path_info: dict) -> bool:
        """True when a path is actually serving a live stream right now.

        Experimentally verified on v1.19.3: ``online`` is true even when a
        sourceOnDemand pull is not running, so it cannot be used. The reliable
        indicators are ``available`` (source connected + tracks present) and a
        non-empty ``tracks2`` list.
        """
        if path_info.get("available") is True:
            return True
        if path_info.get("tracks2"):
            return True
        if path_info.get("ready") is True:
            return True
        if path_info.get("state") == "publishing":
            return True
        if path_info.get("ready") and (path_info.get("publishings") or path_info.get("publishers")):
            return True
        return False

    async def path_exists(self, name: str) -> bool:
        return name in await self._list_paths()

    async def publishing_paths(self) -> set[str]:
        """Names of all paths currently publishing (camera online = stream live)."""
        return {name for name, info in (await self._list_paths()).items() if self._is_publishing(info)}

    async def is_publishing(self, name: str) -> bool:
        info = (await self._list_paths()).get(name)
        return bool(info) and self._is_publishing(info)

    async def add_path(
        self, name: str, source_url: str, *, invalidate_cache: bool = True
    ) -> bool:
        """Register or update an RTSP pull source with MediaMTX.

        ``sourceOnDemand`` keeps the source stopped until a viewer connects
        (WHEP), which keeps 100 idle cameras from consuming bandwidth.

        Uses ``replace`` rather than ``add`` because both re-running NVR channel
        discovery and the startup re-registration sweep hit paths that already
        exist; ``add`` answers those with 400 "path already exists", which would
        park every healthy channel in the ``error`` state.

        Set ``invalidate_cache=False`` when registering many paths in a batch
        (e.g. the startup reconciliation sweep) and invalidate the shared path
        list cache once afterwards instead of once per path.
        """
        try:
            response = await self._client.post(
                f"/v3/config/paths/replace/{name}",
                json={
                    "source": source_url,
                    "sourceOnDemand": True,
                    # Pull the source over TCP: packets arrive in order, the
                    # browser's jitter buffer stays tiny, which keeps WHEP
                    # latency low and freezes rare even at 100 live cameras.
                    "rtspTransport": "tcp",
                    # Start the pull within 3s when a viewer connects so the
                    # stream appears almost instantly instead of waiting the
                    # default 10s.
                    "sourceOnDemandStartTimeout": "3s",
                },
            )
            response.raise_for_status()
            if invalidate_cache:
                await self._invalidate()
            logger.info("Registered MediaMTX path %s -> %s", name, source_url)
            return True
        except httpx.HTTPError as exc:
            logger.error("Failed to register MediaMTX path %s: %s", name, exc)
            return False

    async def list_paths(self) -> dict[str, dict]:
        """Current MediaMTX path name -> info mapping (shared cache)."""
        return await self._list_paths()

    async def invalidate_paths_cache(self) -> None:
        """Drop the shared path-list cache so the next read re-fetches."""
        await self._invalidate()

    async def remove_path(self, name: str) -> bool:
        try:
            response = await self._client.delete(f"/v3/config/paths/delete/{name}")
            if response.status_code not in (200, 404):
                response.raise_for_status()
            await self._invalidate()
            return True
        except httpx.HTTPError as exc:
            logger.error("Failed to remove MediaMTX path %s: %s", name, exc)
            return False


mediamtx = MediaMTXClient()
