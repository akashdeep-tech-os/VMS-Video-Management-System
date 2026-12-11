"""Camera status: background health monitoring + read-only API access.

Checking ONVIF reachability means one TCP connect per camera (up to 2 s
each). Doing that inside API requests couples response latency to the
camera network and, with a shared 15 s TTL, produces synchronized probe
storms when many keys expire at once. Instead:

* ``CameraStatusMonitor`` — an asyncio task started/stopped with the app
  lifespan. Each cycle loads the enabled cameras and probes them with
  staggered, jittered start delays under a configurable concurrency
  limit. Every result is written immediately to Redis
  (``vms:status:cam:{id}``, same JSON-bool structure as before) with a
  jittered TTL so status keys never expire together, plus an in-process
  copy used when Redis is unavailable. A cross-worker lock (``cache.lock``)
  keeps multi-worker deployments at one probe per camera per cycle.
* ``CameraStatusService.statuses()`` — read-only: returns the latest
  precomputed status and never probes or waits on camera I/O. MediaMTX
  publishing state is a single local sidecar query, cached as before.

Failure containment: Redis errors fall back to the last local sample, a
camera that cannot be probed is recorded as offline without affecting the
other cameras, overlapping cycles are skipped, and one bad cycle never
stops the monitor loop.
"""

import asyncio
import logging
import random
import time

from sqlalchemy import select

from app.core import cache
from app.core.config import settings
from app.core.database import SessionLocal
from app.models.camera import Camera
from app.schemas.camera import CameraStatus
from app.services import mediamtx
from app.services.onvif import TCP_TIMEOUT, _tcp_reachable

logger = logging.getLogger(__name__)


class CameraStatusService:
    def __init__(self) -> None:
        # In-process fallback: the background monitor's last sample per
        # camera, used only when Redis is unavailable or has no value.
        self._local_cache: dict[int, tuple[float, bool]] = {}

    def record(self, camera_id: int, reachable: bool) -> None:
        """Store the monitor's latest result (local copy next to Redis)."""
        self._local_cache[camera_id] = (time.monotonic(), reachable)

    def _local_reachable(self, camera_id: int) -> bool:
        entry = self._local_cache.get(camera_id)
        if entry is None:
            return False
        checked_at, reachable = entry
        # Fresh for up to two monitor cycles so one missed cycle doesn't
        # flip every camera to offline; the Redis TTL covers the healthy path.
        window = max(
            float(settings.cache_status_ttl),
            settings.status_monitor_interval * 2,
        )
        return reachable if time.monotonic() - checked_at < window else False

    async def _read_reachability(self, camera_id: int) -> bool:
        """Latest precomputed reachability. Never probes the camera."""
        # Fail-open: a Redis miss/error falls through to the local sample.
        cached = await cache.get_json(cache.key_status(camera_id))
        if cached is not None:
            return bool(cached)
        return self._local_reachable(camera_id)

    async def invalidate(self, camera_id: int) -> None:
        """Drop one camera's cached reachability (and the local fallback)."""
        self._local_cache.pop(camera_id, None)
        await cache.delete(cache.key_status(camera_id))

    async def statuses(self, cameras: list[Camera]) -> list[CameraStatus]:
        """Bulk status for all cameras, read-only.

        ONVIF reachability comes from the background monitor's precomputed
        data (Redis, with an in-process fallback); only MediaMTX publishing
        state is queried here — a single local sidecar call, cached as
        before. No TCP probe or camera network I/O happens on this path.
        """
        publishing = await mediamtx.mediamtx.publishing_paths()

        async def one(camera: Camera) -> CameraStatus:
            if not camera.enabled:
                return CameraStatus(camera_id=camera.id, onvif_reachable=False, stream_publishing=False, state="disabled")
            reachable = await self._read_reachability(camera.id)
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


class CameraStatusMonitor:
    """Background TCP prober for camera ONVIF reachability.

    Runs independently of API requests: staggered + jittered probe starts,
    bounded concurrency, jittered status-key TTLs, and cycle-level locking
    so monitoring cycles can never overlap (in-process or across workers).
    """

    def __init__(
        self,
        service: CameraStatusService,
        *,
        interval: float | None = None,
        concurrency: int | None = None,
        stagger_seconds: float | None = None,
        jitter_seconds: float | None = None,
    ) -> None:
        self._service = service
        self.interval = settings.status_monitor_interval if interval is None else interval
        self.concurrency = settings.status_monitor_concurrency if concurrency is None else concurrency
        self.stagger = settings.status_monitor_stagger_seconds if stagger_seconds is None else stagger_seconds
        self.jitter = settings.status_monitor_jitter_seconds if jitter_seconds is None else jitter_seconds
        self._semaphore = asyncio.Semaphore(self.concurrency)
        self._cycle_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle (wired into the FastAPI lifespan)
    # ------------------------------------------------------------------ #
    def start(self) -> None:
        """Start the monitor task; idempotent — never duplicates a task."""
        if self._task is not None and not self._task.done():
            logger.debug("camera status monitor already running")
            return
        self._task = asyncio.create_task(self._run(), name="camera-status-monitor")

    async def stop(self) -> None:
        """Cancel and await the monitor task; safe to call twice."""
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
            logger.warning("camera status monitor stopped with error: %s", exc)

    async def _run(self) -> None:
        logger.info(
            "camera status monitor running (interval=%.1fs, concurrency=%d, "
            "stagger=%.2fs, jitter=%.2fs)",
            self.interval, self.concurrency, self.stagger, self.jitter,
        )
        try:
            while True:
                try:
                    await self.run_cycle()
                except Exception as exc:
                    # A failed cycle must never kill the monitor loop.
                    logger.warning("camera status monitoring cycle failed: %s", exc)
                await asyncio.sleep(self.interval)
        finally:
            logger.info("camera status monitor stopped")

    # ------------------------------------------------------------------ #
    # Probe cycle
    # ------------------------------------------------------------------ #
    async def run_cycle(self) -> int:
        """Probe every enabled camera once; returns the number probed.

        Returns 0 (skipping the cycle) when a previous cycle is still in
        flight or another worker currently holds the monitoring lock.
        """
        if self._cycle_lock.locked():
            logger.debug("previous camera status cycle still running; skipping")
            return 0
        async with self._cycle_lock:
            try:
                cameras = await self._load_enabled_cameras()
            except Exception as exc:
                logger.warning("camera status cycle could not load cameras: %s", exc)
                return 0
            if not cameras:
                return 0
            ttl_base = self._status_ttl_base(len(cameras))
            try:
                # Cross-worker election: one worker probes per cycle, so a
                # multi-worker deployment keeps its one-probe-per-camera
                # budget (Redis absent/failed -> fail-open, everyone probes).
                async with cache.lock(
                    "status-monitor",
                    ttl_ms=self._lock_ttl_ms(len(cameras)),
                    wait_ms=0,
                ):
                    return await self._probe_all(cameras, ttl_base)
            except TimeoutError:
                logger.debug("another worker holds the monitoring lock; skipping cycle")
                return 0

    async def _probe_all(self, cameras: list[Camera], ttl_base: float) -> int:
        cycle_started = time.monotonic()
        results = await asyncio.gather(
            *(
                self._probe_and_record(index, camera, ttl_base)
                for index, camera in enumerate(cameras)
            ),
            return_exceptions=True,
        )
        errors = sum(1 for result in results if isinstance(result, BaseException))
        reachable = sum(1 for result in results if result is True)
        elapsed = time.monotonic() - cycle_started
        if errors:
            # One aggregated warning per cycle instead of per-camera noise.
            logger.warning(
                "camera status cycle: %d/%d probes errored in %.2fs",
                errors, len(cameras), elapsed,
            )
        else:
            logger.debug(
                "camera status cycle: %d cameras in %.2fs (%d reachable)",
                len(cameras), elapsed, reachable,
            )
        return len(cameras)

    def _worst_cycle_seconds(self, camera_count: int) -> float:
        """Upper bound on one cycle: staggered starts plus TCP batches."""
        return (
            camera_count * self.stagger
            + (camera_count / max(1, self.concurrency)) * (TCP_TIMEOUT + 1.0)
        )

    def _lock_ttl_ms(self, camera_count: int) -> int:
        """Lock lifetime covering a full worst-case cycle, plus margin.

        The lock must never expire while its holder is still probing (a
        crashed holder's lock simply times out).
        """
        return int((self._worst_cycle_seconds(camera_count) + 5.0) * 1000)

    def _status_ttl_base(self, camera_count: int) -> float:
        """Lower bound for status-key TTLs: one full monitoring period.

        A period is ``interval + cycle duration`` (the loop sleeps *after*
        each cycle), so keys must outlive both or they would expire between
        cycles and readers would see avoidable misses.
        """
        return self.interval + self._worst_cycle_seconds(camera_count)

    async def _probe(self, camera: Camera) -> bool:
        """One bounded TCP probe; runs in a worker thread."""
        async with self._semaphore:
            return await asyncio.to_thread(
                _tcp_reachable, camera.ip_address, camera.onvif_port
            )

    async def _probe_and_record(self, index: int, camera: Camera, ttl_base: float) -> bool:
        # Staggered start (index * base) plus randomized jitter so probe
        # waves never line up across cameras or across workers.
        delay = index * self.stagger + (random.uniform(0, self.jitter) if self.jitter > 0 else 0.0)
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            reachable = await self._probe(camera)
        except Exception as exc:
            # One unreachable/broken camera must never interrupt the rest.
            logger.debug(
                "probe failed for camera %s (%s): %s",
                camera.id, camera.ip_address, exc,
            )
            reachable = False
        await self._record(camera.id, reachable, ttl_base)
        return reachable

    async def _record(self, camera_id: int, reachable: bool, ttl_base: float) -> None:
        # Per-camera TTL jitter: cameras probed in the same cycle never
        # expire together (writes are already staggered in time).
        ttl = ttl_base + random.uniform(0, self.interval / 3)
        try:
            await cache.set_json(cache.key_status(camera_id), reachable, ttl)
        except Exception as exc:  # pragma: no cover - cache helpers are fail-open
            logger.debug("could not store status for camera %s: %s", camera_id, exc)
        self._service.record(camera_id, reachable)

    async def _load_enabled_cameras(self) -> list[Camera]:
        """Enabled cameras for this cycle (detached; all columns loaded)."""
        with SessionLocal() as db:
            return list(
                db.scalars(
                    select(Camera).where(Camera.enabled == True).order_by(Camera.id)
                ).all()
            )


status_service = CameraStatusService()
status_monitor = CameraStatusMonitor(status_service)
