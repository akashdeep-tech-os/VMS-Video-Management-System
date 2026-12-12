"""Background MediaMTX path reconciliation.

MediaMTX forgets all dynamically-added paths when it restarts, so the enabled
camera registry must be re-applied. Doing that synchronously in the FastAPI
lifespan blocks the entire service: one sweep is ``N`` cameras x roughly 4
sequential operations (3 MediaMTX HTTP calls + 1 DB commit) each, so a
1,000-camera fleet means ~4,000 sequential round-trips before the app accepts
a single request.

Instead, the sweep runs as a background task that starts as soon as the app
accepts traffic:

* **Non-blocking:** the lifespan yields immediately; traffic is served while
  paths are (re)registered in the background.
* **Bounded concurrency:** a semaphore caps in-flight ``add_path`` calls
  (default 16), so MediaMTX is never hammered with thousands of concurrent
  requests.
* **Diff reconciliation:** a single ``paths/list`` call captures current
  MediaMTX state; only missing or source-changed paths are (re)registered. An
  up-to-date MediaMTX needs zero HTTP calls.
* **Single DB transaction:** ``stream_state`` is updated for every camera in
  one commit at the end of the sweep, instead of one commit per camera.

The job repeats every ``interval`` seconds so a MediaMTX restart is
self-healing, and overlapping sweeps are skipped.
"""

import asyncio
import logging

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.camera import Camera
from app.services import mediamtx
from app.services.onvif import (
    build_rtsp_url,
    derive_mobile_path,
    derive_sub_path,
)

logger = logging.getLogger(__name__)


class CameraRegistrationJob:
    """Reconcile MediaMTX paths with the enabled-camera registry in the
    background, never blocking the API request path."""

    def __init__(
        self,
        *,
        concurrency: int | None = None,
        interval: float | None = None,
    ) -> None:
        self.concurrency = (
            settings.media_mtx_register_concurrency
            if concurrency is None
            else concurrency
        )
        self.interval = (
            settings.media_mtx_register_interval if interval is None else interval
        )
        self._semaphore = asyncio.Semaphore(self.concurrency)
        self._cycle_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle (wired into the FastAPI lifespan)
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        """Start the background reconciliation task; idempotent."""
        if self._task is not None and not self._task.done():
            logger.debug("media-mtx registration job already running")
            return
        self._task = asyncio.create_task(self._run(), name="media-mtx-register")

    async def stop(self) -> None:
        """Cancel and await the background task; safe to call twice."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # pragma: no cover - defensive shutdown path
            logger.warning("media-mtx registration job stopped with error: %s", exc)

    async def _run(self) -> None:
        logger.info(
            "media-mtx registration job running (concurrency=%d, interval=%.0fs)",
            self.concurrency,
            self.interval,
        )
        try:
            while True:
                try:
                    await self.reconcile()
                except Exception as exc:
                    # One failed sweep must never kill the job.
                    logger.warning("media-mtx registration sweep failed: %s", exc)
                await asyncio.sleep(self.interval)
        finally:
            logger.info("media-mtx registration job stopped")

    # ------------------------------------------------------------------ #
    # Reconciliation sweep
    # ------------------------------------------------------------------ #
    async def reconcile(self) -> None:
        """Apply missing/changed MediaMTX paths for enabled cameras.

        Skips the sweep entirely when a previous one is still in flight.
        """
        if self._cycle_lock.locked():
            logger.debug("previous media-mtx sweep still running; skipping")
            return
        async with self._cycle_lock:
            await self._sweep()

    async def _sweep(self) -> None:
        cameras = await self._load_enabled_cameras()
        if not cameras:
            return

        # One list call captures current MediaMTX state; the shared cache
        # makes this cheap when another worker just refreshed it.
        existing = await mediamtx.mediamtx.list_paths()

        todo: list[tuple[int, str, str]] = []
        for cam in cameras:
            for name, source in self._desired_paths(cam):
                info = existing.get(name)
                if info is None or info.get("source") != source:
                    todo.append((cam.id, name, source))

        # Every camera whose paths are already in MediaMTX counts as
        # registered; only missing/changed paths need an HTTP call.
        success: dict[int, bool] = {cam.id: True for cam in cameras}

        if not todo:
            logger.debug(
                "MediaMTX paths already in sync for %d camera(s)", len(cameras)
            )
        else:
            logger.info(
                "Registering %d MediaMTX path(s) for %d camera(s) (concurrency=%d)",
                len(todo),
                len(cameras),
                self.concurrency,
            )
            results = await asyncio.gather(
                *(self._register_one(cid, name, source) for cid, name, source in todo),
                return_exceptions=True,
            )

            # Drop the shared path-list cache once after the whole sweep instead
            # of once per path.
            await mediamtx.mediamtx.invalidate_paths_cache()

            for (cid, _name, _source), result in zip(todo, results):
                if isinstance(result, BaseException) or result is not True:
                    success[cid] = False

        self._update_stream_state(cameras, success)

        ok_count = sum(1 for value in success.values() if value)
        logger.info(
            "MediaMTX registration sweep done: %d/%d camera(s) fully registered",
            ok_count,
            len(cameras),
        )

    async def _register_one(self, camera_id: int, name: str, source: str) -> bool:
        async with self._semaphore:
            return await mediamtx.mediamtx.add_path(
                name, source, invalidate_cache=False
            )

    @staticmethod
    def _desired_paths(cam: Camera) -> list[tuple[str, str]]:
        """The (path_name, source_url) tuples MediaMTX should hold for one
        camera: main, sub, and mobile streams."""
        source = build_rtsp_url(
            cam.ip_address, cam.rtsp_port, cam.rtsp_path,
            cam.username, cam.password,
        )
        paths = [(mediamtx.path_name(cam.id), source)]

        sub_path = cam.rtsp_sub_path or derive_sub_path(cam.rtsp_path)
        if sub_path:
            sub_source = build_rtsp_url(
                cam.ip_address, cam.rtsp_port, sub_path,
                cam.username, cam.password,
            )
        else:
            sub_source = source
        paths.append((mediamtx.sub_path_name(cam.id), sub_source))

        mobile_path = cam.rtsp_mobile_path or derive_mobile_path(
            cam.rtsp_path or sub_path
        )
        if mobile_path:
            mobile_source = build_rtsp_url(
                cam.ip_address, cam.rtsp_port, mobile_path,
                cam.username, cam.password,
            )
        else:
            mobile_source = sub_source
        paths.append((mediamtx.mobile_path_name(cam.id), mobile_source))
        return paths

    def _update_stream_state(
        self, cameras: list[Camera], success: dict[int, bool]
    ) -> None:
        """Persist the registration outcome for every camera in one
        transaction (one commit for the whole fleet)."""
        with SessionLocal() as db:
            for cam in cameras:
                db_cam = db.get(Camera, cam.id)
                if db_cam:
                    db_cam.stream_state = (
                        "registered" if success.get(cam.id, False) else "error"
                    )
            db.commit()

    async def _load_enabled_cameras(self) -> list[Camera]:
        """Enabled cameras for this sweep (detached; all columns loaded)."""
        with SessionLocal() as db:
            return list(
                db.scalars(
                    select(Camera).where(Camera.enabled == True).order_by(Camera.id)
                ).all()
            )


registration_job = CameraRegistrationJob()
