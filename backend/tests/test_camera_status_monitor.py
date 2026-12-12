"""Tests for background camera health monitoring and read-only status APIs.

Run from ``backend/``:

    python -m unittest discover -s tests -v

Stdlib only (``unittest``) — no extra test dependencies. Redis is simulated
with an in-process fake so no server is required; the FastAPI endpoints are
exercised through TestClient *without* lifespan (no Redis init, no DB
bootstrap, no MediaMTX re-registration).
"""

import asyncio
import json
import threading
import time
import unittest
from unittest import mock

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import cache, redis as redis_conn
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.camera import Camera
from app.services import mediamtx
from app.services.status import CameraStatusMonitor, status_monitor, status_service

STATUS_FIELDS = {"camera_id", "onvif_reachable", "stream_publishing", "state"}


class FakeRedis:
    """Minimal async Redis stand-in for cache/lock primitives."""

    def __init__(self, store=None, *, fail_reads=False, fail_writes=False, deny_locks=False):
        self.store = dict(store or {})
        self.ttls: dict[str, int] = {}
        self.fail_reads = fail_reads
        self.fail_writes = fail_writes
        self.deny_locks = deny_locks

    async def get(self, key):
        if self.fail_reads:
            raise ConnectionError("redis unavailable")
        return self.store.get(key)

    async def set(self, key, value, px=None, nx=None, ex=None):
        if nx and self.deny_locks:
            return None  # simulate lock contention
        if self.fail_writes:
            raise ConnectionError("redis unavailable")
        if nx and key in self.store:
            return None
        self.store[key] = value
        if px is not None:
            self.ttls[key] = px
        return True

    async def delete(self, *keys):
        for key in keys:
            self.store.pop(key, None)
        return len(keys)

    async def eval(self, script, numkeys, *args):
        if numkeys >= 1 and args:
            self.store.pop(args[0], None)  # Lua compare-and-delete release
        return 0


def make_camera(cid, *, ip=None, enabled=True, manufacturer=None, name=None):
    """Transient Camera (no DB) with every field the status paths touch."""
    return Camera(
        id=cid,
        name=name or f"Cam {cid}",
        ip_address=ip or f"10.0.0.{cid}",
        onvif_port=80,
        enabled=enabled,
        manufacturer=manufacturer,
    )


class StatusTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        status_service._local_cache.clear()
        self.addCleanup(self._reset_state)

    def _reset_state(self):
        status_service._local_cache.clear()
        redis_conn._client = None
        redis_conn._fail_count = 0
        redis_conn._fail_until = 0.0

    def install_redis(self, fake):
        redis_conn._client = fake

    def forbid_probes(self):
        """Fail the test if anything runs a TCP probe (returns the mock)."""
        patcher = mock.patch(
            "app.services.status._tcp_reachable",
            side_effect=AssertionError("TCP probe attempted"),
        )
        probe = patcher.start()
        self.addCleanup(patcher.stop)
        return probe

    def patch_publishing(self, paths=None):
        patcher = mock.patch.object(
            mediamtx.mediamtx,
            "publishing_paths",
            new=mock.AsyncMock(return_value=set(paths or ())),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_monitor(self, cameras, **kwargs):
        defaults = dict(
            interval=5.0, concurrency=4, stagger_seconds=0.0, jitter_seconds=0.0
        )
        defaults.update(kwargs)
        monitor = CameraStatusMonitor(status_service, **defaults)
        monitor._load_enabled_cameras = mock.AsyncMock(return_value=list(cameras))
        return monitor


# --------------------------------------------------------------------------- #
# 1. API read path: precomputed only, never probes
# --------------------------------------------------------------------------- #
class ReadOnlyStatusServiceTests(StatusTestCase):
    async def test_statuses_reads_cached_value_without_probing(self):
        probe = self.forbid_probes()
        self.patch_publishing()
        status_service.record(1, True)
        status_service.record(2, False)

        statuses = await status_service.statuses(
            [make_camera(1), make_camera(2), make_camera(3, enabled=False)]
        )

        by_id = {s.camera_id: s for s in statuses}
        self.assertEqual(by_id[1].state, "online")
        self.assertTrue(by_id[1].onvif_reachable)
        self.assertEqual(by_id[2].state, "offline")
        self.assertFalse(by_id[2].onvif_reachable)
        self.assertEqual(by_id[3].state, "disabled")
        self.assertEqual(set(by_id[1].model_dump()), STATUS_FIELDS)
        self.assertEqual(probe.call_count, 0)

    async def test_statuses_reads_precomputed_value_from_redis(self):
        probe = self.forbid_probes()
        self.patch_publishing()
        self.install_redis(
            FakeRedis(
                store={
                    cache.key_status(1): json.dumps(True),
                    cache.key_status(2): json.dumps(False),
                }
            )
        )

        statuses = await status_service.statuses([make_camera(1), make_camera(2)])

        by_id = {s.camera_id: s for s in statuses}
        self.assertEqual(by_id[1].state, "online")
        self.assertEqual(by_id[2].state, "offline")
        self.assertEqual(probe.call_count, 0)

    async def test_missing_cache_returns_offline_gracefully(self):
        probe = self.forbid_probes()
        self.patch_publishing()

        statuses = await status_service.statuses([make_camera(1)])

        self.assertEqual(statuses[0].state, "offline")
        self.assertFalse(statuses[0].onvif_reachable)
        self.assertEqual(probe.call_count, 0)

    async def test_redis_failure_falls_back_to_last_local_sample(self):
        probe = self.forbid_probes()
        self.patch_publishing()
        self.install_redis(FakeRedis(fail_reads=True, fail_writes=True))
        status_service.record(1, True)

        statuses = await status_service.statuses([make_camera(1), make_camera(2)])

        by_id = {s.camera_id: s for s in statuses}
        self.assertEqual(by_id[1].state, "online")   # last local sample
        self.assertEqual(by_id[2].state, "offline")  # nothing known -> offline
        self.assertEqual(probe.call_count, 0)

    async def test_stale_local_sample_expires_to_offline(self):
        self.patch_publishing()
        status_service.record(1, True)
        # Age the sample beyond the freshness window.
        window = max(
            float(settings.cache_status_ttl), settings.status_monitor_interval * 2
        )
        ts, reachable = status_service._local_cache[1]
        status_service._local_cache[1] = (ts - window - 1, reachable)

        statuses = await status_service.statuses([make_camera(1)])

        self.assertEqual(statuses[0].state, "offline")


# --------------------------------------------------------------------------- #
# 2. Background monitor: cycles, staggering, jitter, concurrency, isolation
# --------------------------------------------------------------------------- #
class StatusMonitorTests(StatusTestCase):
    async def test_cycle_updates_status_and_apis_read_it(self):
        self.patch_publishing()
        fake = FakeRedis()
        self.install_redis(fake)
        monitor = self.make_monitor([make_camera(1), make_camera(2)])
        with mock.patch(
            "app.services.status._tcp_reachable",
            side_effect=lambda host, port, timeout=None: host == "10.0.0.1",
        ):
            probed = await monitor.run_cycle()

        self.assertEqual(probed, 2)
        # Stored under the pre-existing key/structure (JSON bool).
        self.assertEqual(json.loads(fake.store[cache.key_status(1)]), True)
        self.assertEqual(json.loads(fake.store[cache.key_status(2)]), False)
        statuses = await status_service.statuses([make_camera(1), make_camera(2)])
        by_id = {s.camera_id: s for s in statuses}
        self.assertEqual(by_id[1].state, "online")
        self.assertEqual(by_id[2].state, "offline")
        self.assertEqual(status_service._local_cache[1][1], True)

    async def test_probes_start_staggered(self):
        starts: list[float] = []

        def fake_tcp(host, port, timeout=None):
            starts.append(time.monotonic())
            return True

        cameras = [make_camera(i) for i in range(1, 7)]
        monitor = self.make_monitor(
            cameras, stagger_seconds=0.02, jitter_seconds=0.0, concurrency=10
        )
        with mock.patch("app.services.status._tcp_reachable", side_effect=fake_tcp):
            probed = await monitor.run_cycle()

        self.assertEqual(probed, 6)
        self.assertEqual(len(starts), 6)
        # 5 gaps * 0.02 s: probes must be spread out, not fired at once.
        self.assertGreaterEqual(max(starts) - min(starts), 0.07)

    async def test_randomized_jitter_delays_probe_starts(self):
        starts: list[float] = []

        def fake_tcp(host, port, timeout=None):
            starts.append(time.monotonic())
            return True

        cameras = [make_camera(i) for i in range(1, 4)]
        monitor = self.make_monitor(
            cameras, stagger_seconds=0.0, jitter_seconds=0.05
        )
        t0 = time.monotonic()
        with mock.patch(
            "app.services.status.random.uniform", lambda lo, hi: hi
        ), mock.patch("app.services.status._tcp_reachable", side_effect=fake_tcp):
            await monitor.run_cycle()

        # Forced to the maximum jitter: every probe must start >= 50 ms late.
        self.assertEqual(len(starts), 3)
        self.assertGreaterEqual(min(starts) - t0, 0.045)

    async def test_concurrency_is_bounded(self):
        lock = threading.Lock()
        active = 0
        max_active = 0

        def slow_tcp(host, port, timeout=None):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with lock:
                active -= 1
            return True

        cameras = [make_camera(i) for i in range(1, 7)]
        monitor = self.make_monitor(cameras, concurrency=2)
        with mock.patch("app.services.status._tcp_reachable", side_effect=slow_tcp):
            probed = await monitor.run_cycle()

        self.assertEqual(probed, 6)
        self.assertLessEqual(max_active, 2)

    async def test_cycles_do_not_overlap(self):
        cameras = [make_camera(i) for i in (1, 2, 3)]
        monitor = self.make_monitor(cameras, concurrency=4)
        probe_started = asyncio.Event()
        release = asyncio.Event()
        probed: list[int] = []

        async def blocking_probe(camera):
            probed.append(camera.id)
            probe_started.set()
            await release.wait()
            return True

        monitor._probe = blocking_probe

        task = asyncio.create_task(monitor.run_cycle())
        await asyncio.wait_for(probe_started.wait(), timeout=2)

        # First cycle in flight: a second cycle must be skipped, not queued.
        skipped = await monitor.run_cycle()
        self.assertEqual(skipped, 0)
        self.assertEqual(len(probed), 3)  # no extra probes were started

        release.set()
        self.assertEqual(await task, 3)

    async def test_failed_probe_does_not_interrupt_other_cameras(self):
        self.patch_publishing()

        def flaky(host, port, timeout=None):
            if host == "10.0.0.2":
                raise RuntimeError("boom")
            return True

        cameras = [make_camera(1), make_camera(2), make_camera(3)]
        monitor = self.make_monitor(cameras)
        with mock.patch("app.services.status._tcp_reachable", side_effect=flaky):
            probed = await monitor.run_cycle()

        self.assertEqual(probed, 3)
        statuses = await status_service.statuses(cameras)
        by_id = {s.camera_id: s for s in statuses}
        self.assertEqual(by_id[1].state, "online")
        self.assertEqual(by_id[2].state, "offline")  # failed probe -> offline
        self.assertEqual(by_id[3].state, "online")

    async def test_redis_write_failure_still_records_status_locally(self):
        self.patch_publishing()
        self.install_redis(FakeRedis(fail_writes=True))
        cameras = [make_camera(1), make_camera(2)]
        monitor = self.make_monitor(cameras)
        with mock.patch(
            "app.services.status._tcp_reachable", return_value=True
        ):
            probed = await monitor.run_cycle()

        self.assertEqual(probed, 2)
        self.assertEqual(status_service._local_cache[1][1], True)
        self.assertEqual(status_service._local_cache[2][1], True)
        # API keeps working off the local sample during the Redis outage.
        statuses = await status_service.statuses(cameras)
        self.assertTrue(all(s.state == "online" for s in statuses))

    async def test_cycle_skipped_when_monitor_lock_is_held(self):
        probe = self.forbid_probes()
        self.patch_publishing()
        self.install_redis(FakeRedis(deny_locks=True))
        monitor = self.make_monitor([make_camera(1), make_camera(2)])

        skipped = await monitor.run_cycle()

        self.assertEqual(skipped, 0)
        self.assertEqual(probe.call_count, 0)

    async def test_status_key_ttl_is_jittered_but_covers_full_period(self):
        fake = FakeRedis()
        self.install_redis(fake)
        monitor = self.make_monitor(
            [make_camera(i) for i in range(1, 7)],
            interval=10.0,
            stagger_seconds=0.1,
            concurrency=4,
        )
        ttl_base = monitor._status_ttl_base(6)
        # A full period is interval + cycle duration: the TTL lower bound
        # must cover both, or keys would expire between cycles.
        worst_cycle = 6 * 0.1 + (6 / 4) * 3.0
        self.assertGreaterEqual(ttl_base, 10.0 + worst_cycle)
        self.assertGreater(ttl_base, 10.0)

        with mock.patch(
            "app.services.status.random.uniform", side_effect=[1.0, 4.0]
        ):
            await monitor._record(1, True, ttl_base)
            await monitor._record(2, False, ttl_base)

        # Per-camera jitter on top of the base: distinct expiry times.
        self.assertEqual(fake.ttls[cache.key_status(1)], int((ttl_base + 1.0) * 1000))
        self.assertEqual(fake.ttls[cache.key_status(2)], int((ttl_base + 4.0) * 1000))
        self.assertEqual(fake.store[cache.key_status(1)], "true")
        self.assertEqual(status_service._local_cache[2][1], False)

    async def test_invalidated_camera_reads_offline_until_reprobed(self):
        self.patch_publishing()
        status_service.record(7, True)
        await status_service.invalidate(7)
        self.assertNotIn(7, status_service._local_cache)

        statuses = await status_service.statuses([make_camera(7)])
        self.assertEqual(statuses[0].state, "offline")


# --------------------------------------------------------------------------- #
# 3. Background task lifecycle (start/stop + FastAPI lifespan wiring)
# --------------------------------------------------------------------------- #
class MonitorLifecycleTests(StatusTestCase):
    async def test_start_is_idempotent_and_stop_cleans_up(self):
        monitor = self.make_monitor([], interval=0.05)
        monitor.start()
        first = monitor._task
        self.assertIsNotNone(first)

        monitor.start()  # duplicate start must not create a second task
        self.assertIs(monitor._task, first)

        await asyncio.sleep(0.12)  # a couple of cycles over an empty list
        self.assertFalse(first.done())

        await monitor.stop()
        self.assertTrue(first.done())
        self.assertIsNone(monitor._task)

        await monitor.stop()  # idempotent
        self.assertIsNone(monitor._task)

    async def test_monitor_loop_survives_cycle_failure(self):
        monitor = self.make_monitor([], interval=0.05)
        monitor._load_enabled_cameras = mock.AsyncMock(
            side_effect=[RuntimeError("db down"), [], []]
        )
        monitor.start()
        try:
            await asyncio.sleep(0.15)
            self.assertFalse(monitor._task.done())  # still running
            self.assertGreaterEqual(monitor._load_enabled_cameras.call_count, 2)
        finally:
            await monitor.stop()

    async def test_lifespan_starts_and_stops_monitor(self):
        from app import main as main_module

        monitor = status_monitor
        try:
            with mock.patch.object(
                main_module, "init_redis", new=mock.AsyncMock()
            ), mock.patch.object(
                main_module, "ensure_bootstrap_admin"
            ), mock.patch.object(
                main_module.registration_job, "start", new=mock.MagicMock()
            ), mock.patch.object(
                main_module.registration_job, "stop", new=mock.AsyncMock()
            ), mock.patch.object(
                main_module, "close_redis", new=mock.AsyncMock()
            ), mock.patch.object(
                mediamtx.mediamtx, "close", new=mock.AsyncMock()
            ), mock.patch.object(
                monitor, "_load_enabled_cameras", new=mock.AsyncMock(return_value=[])
            ):
                async with main_module.lifespan(main_module.app):
                    self.assertIsNotNone(monitor._task)
                    self.assertFalse(monitor._task.done())
                    await asyncio.sleep(0.01)  # let the first cycle run
                    self.assertFalse(monitor._task.done())
                # Clean shutdown with the lifespan.
                self.assertIsNone(monitor._task)
        finally:
            await monitor.stop()  # safety net if an assertion above failed

        # Global monitor is configured from settings.
        self.assertEqual(status_monitor.interval, settings.status_monitor_interval)
        self.assertEqual(
            status_monitor.concurrency, settings.status_monitor_concurrency
        )


# --------------------------------------------------------------------------- #
# 4. The four affected endpoints: read-only + unchanged response formats
# --------------------------------------------------------------------------- #
class EndpointFormatTests(unittest.TestCase):
    def setUp(self):
        # StaticPool + check_same_thread=False: one shared in-memory
        # connection, usable from TestClient's per-request worker threads.
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        TestSession = sessionmaker(bind=self.engine)
        self.session = TestSession()
        self.session.add_all(
            [
                Camera(name="Cam One", ip_address="10.0.0.1", manufacturer="StationA"),
                Camera(name="Cam Two", ip_address="10.0.0.2", manufacturer="StationA"),
                Camera(name="Cam Three", ip_address="10.0.0.3", enabled=False),
            ]
        )
        self.session.commit()

        def override_get_db():
            try:
                yield self.session
            finally:
                pass

        fastapi_app.dependency_overrides[get_db] = override_get_db
        self.addCleanup(
            lambda: fastapi_app.dependency_overrides.pop(get_db, None)
        )
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)

        status_service._local_cache.clear()
        self.addCleanup(status_service._local_cache.clear)
        # Precomputed statuses for the two enabled cameras.
        status_service.record(1, True)
        status_service.record(2, False)

        publishing = mock.patch.object(
            mediamtx.mediamtx,
            "publishing_paths",
            new=mock.AsyncMock(return_value=set()),
        )
        publishing.start()
        self.addCleanup(publishing.stop)

        # Tripwire: API requests must never run a TCP probe.
        probe_patcher = mock.patch(
            "app.services.status._tcp_reachable",
            side_effect=AssertionError("API must not probe cameras"),
        )
        self.probe = probe_patcher.start()
        self.addCleanup(probe_patcher.stop)

        self.client = TestClient(fastapi_app)

    def test_cameras_statuses_format_and_read_only(self):
        resp = self.client.get("/api/v1/cameras/statuses")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body), 3)
        for item in body:
            self.assertEqual(set(item), STATUS_FIELDS)

        by_id = {item["camera_id"]: item for item in body}
        self.assertEqual(by_id[1]["state"], "online")
        self.assertTrue(by_id[1]["onvif_reachable"])
        self.assertEqual(by_id[2]["state"], "offline")
        self.assertFalse(by_id[2]["onvif_reachable"])
        self.assertEqual(by_id[3]["state"], "disabled")
        self.assertFalse(by_id[3]["onvif_reachable"])
        for item in body:
            self.assertFalse(item["stream_publishing"])
        self.assertEqual(self.probe.call_count, 0)

    def test_dashboard_stats_format(self):
        resp = self.client.get("/api/v1/dashboard/stats")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body),
            {
                "total", "enabled", "online", "offline",
                "disabled", "live_streams", "cpu", "memory",
            },
        )
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["enabled"], 2)
        self.assertEqual(body["online"], 1)
        self.assertEqual(body["offline"], 1)
        self.assertEqual(body["disabled"], 1)
        self.assertEqual(body["live_streams"], 0)
        self.assertEqual(self.probe.call_count, 0)

    def test_dashboard_summary_format(self):
        resp = self.client.get("/api/v1/dashboard/summary")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(
            set(body), {"users", "cameras", "online", "offline", "alerts"}
        )
        self.assertEqual(body["users"], {"total": 0, "active": 0})
        self.assertEqual(body["cameras"], {"total": 3, "stations": 1})
        self.assertEqual(body["online"], {"count": 1, "uptime_pct": 50.0})
        self.assertEqual(body["offline"], {"count": 1})
        self.assertEqual(body["alerts"], {"total": 0, "critical": 0})
        self.assertEqual(self.probe.call_count, 0)

    def test_dashboard_camera_stats_format(self):
        resp = self.client.get("/api/v1/dashboard/camera-stats")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(len(body), 2)
        for item in body:
            self.assertEqual(
                set(item), {"station_name", "total", "working", "non_working"}
            )
        by_station = {item["station_name"]: item for item in body}
        self.assertEqual(
            by_station["StationA"],
            {"station_name": "StationA", "total": 2, "working": 1, "non_working": 1},
        )
        self.assertEqual(
            by_station["Unknown"],
            {"station_name": "Unknown", "total": 1, "working": 0, "non_working": 1},
        )
        # Sorted by fleet size, descending.
        self.assertEqual(body[0]["station_name"], "StationA")
        self.assertEqual(self.probe.call_count, 0)

    def test_missing_status_cache_still_returns_valid_response(self):
        status_service._local_cache.clear()

        resp = self.client.get("/api/v1/cameras/statuses")
        self.assertEqual(resp.status_code, 200)
        by_id = {item["camera_id"]: item for item in resp.json()}
        self.assertEqual(by_id[1]["state"], "offline")  # graceful, not an error
        self.assertEqual(by_id[3]["state"], "disabled")
        self.assertEqual(self.probe.call_count, 0)


if __name__ == "__main__":
    unittest.main()
