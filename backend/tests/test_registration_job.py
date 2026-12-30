"""Tests for the background MediaMTX registration job (bottleneck #2 fix).

Verifies that the startup sweep no longer blocks the API, applies only
missing/changed paths (diff reconciliation), bounds concurrency, and commits
stream_state once per sweep instead of once per camera.

Run from ``backend/``:

    python -m unittest tests.test_registration_job -v
"""

import asyncio
import threading
import unittest
from unittest import mock

from sqlalchemy import create_engine
from sqlalchemy.orm import Session as ORMSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.routes import cameras as camera_routes
from app.core.database import Base
from app.models.camera import Camera
from app.schemas.camera import CameraCreateRtsp
from app.services import mediamtx
from app.services.onvif import build_rtsp_url
from app.services.registration import CameraRegistrationJob, registration_job


def make_camera(cid, *, ip=None, enabled=True, rtsp_path="/stream/main", username="", password=""):
    return Camera(
        id=cid,
        name=f"Cam {cid}",
        ip_address=ip or f"10.0.0.{cid}",
        rtsp_port=554,
        rtsp_path=rtsp_path,
        username=username,
        password=password,
        enabled=enabled,
        onvif_port=80,
    )


def cam_source(cam: Camera) -> str:
    """The main-stream source URL the job would register for one camera."""
    return build_rtsp_url(cam.ip_address, cam.rtsp_port, cam.rtsp_path, cam.username, cam.password)


def new_session(engine):
    return sessionmaker(bind=engine)()


class RegistrationJobTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        # The job calls SessionLocal() once per DB access; give it a factory
        # that returns a fresh session each time (mirrors production).
        self.session_patcher = mock.patch(
            "app.services.registration.SessionLocal",
            side_effect=lambda: new_session(self.engine),
        )
        self.session_patcher.start()
        self.addCleanup(self.session_patcher.stop)
        self.addCleanup(self.engine.dispose)

    def _add(self, *cameras):
        sess = new_session(self.engine)
        try:
            sess.add_all(cameras)
            sess.commit()
        finally:
            sess.close()

    def _stream_states(self, ids):
        sess = new_session(self.engine)
        try:
            return {cid: sess.get(Camera, cid).stream_state for cid in ids}
        finally:
            sess.close()

    def _stub_mediamtx(self, existing: dict, add_path_side_effect=None):
        calls: list[tuple[str, str]] = []

        async def fake_list_paths():
            return dict(existing)

        async def fake_add_path(name, source, *, invalidate_cache=True):
            calls.append((name, source))
            if add_path_side_effect is not None:
                raise add_path_side_effect
            return True

        return calls, fake_list_paths, fake_add_path

    async def test_rtsp_registration_preserves_encoded_credentials_and_stream_paths(self):
        source = "rtsp://fixture%2Boperator:fixture%40pass%3A%23%25@10.0.0.19:8554/live?channel=2&subtype=0"
        sub_source = source.replace("subtype=0", "subtype=1")
        calls, _, add_path = self._stub_mediamtx({})
        with new_session(self.engine) as session, \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=add_path), \
             mock.patch.object(camera_routes.cache, "invalidate_camera_caches", new_callable=mock.AsyncMock):
            camera = await camera_routes.create_camera_rtsp(
                CameraCreateRtsp(name="Fixture stream", rtsp_url=source, rtsp_sub_url=sub_source), session,
            )
            self.assertEqual((camera.username, camera.password), ("fixture+operator", "fixture@pass:#%"))
            self.assertEqual(calls[:2], [(mediamtx.path_name(camera.id), source),
                                         (mediamtx.sub_path_name(camera.id), sub_source)])

    async def test_already_synced_media_mtx_needs_zero_http_calls(self):
        """Diff reconciliation: paths that already exist with the right source
        are skipped entirely (and the camera is still marked registered)."""
        self._add(make_camera(1))
        want = cam_source(make_camera(1))

        existing = {
            mediamtx.path_name(1): {"source": want},
            mediamtx.sub_path_name(1): {"source": want},
            mediamtx.mobile_path_name(1): {"source": want},
        }
        calls, list_paths, add_path = self._stub_mediamtx(existing)

        job = CameraRegistrationJob(concurrency=4)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=add_path):
            await job.reconcile()

        self.assertEqual(calls, [], "already-synced MediaMTX needs zero HTTP calls")
        self.assertEqual(self._stream_states([1])[1], "registered")

    async def test_missing_paths_are_registered(self):
        """MediaMTX forgot all paths (it restarted): re-register all 3 paths."""
        self._add(make_camera(1))

        calls, list_paths, add_path = self._stub_mediamtx({})

        job = CameraRegistrationJob(concurrency=4)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=add_path):
            await job.reconcile()

        self.assertEqual(len(calls), 3, "exactly 3 paths per camera")
        self.assertEqual(
            {name for name, _ in calls},
            {
                mediamtx.path_name(1),
                mediamtx.sub_path_name(1),
                mediamtx.mobile_path_name(1),
            },
        )
        self.assertEqual(self._stream_states([1])[1], "registered")

    async def test_source_change_triggers_reregistration(self):
        """A path whose source changed is re-registered; unchanged paths skip."""
        self._add(make_camera(1, rtsp_path="/stream/main"))
        want = cam_source(make_camera(1))

        existing = {
            mediamtx.path_name(1): {"source": "rtsp://10.0.0.1:554/old"},
            mediamtx.sub_path_name(1): {"source": want},
            mediamtx.mobile_path_name(1): {"source": want},
        }
        calls, list_paths, add_path = self._stub_mediamtx(existing)

        job = CameraRegistrationJob(concurrency=4)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=add_path):
            await job.reconcile()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], mediamtx.path_name(1))
        self.assertEqual(calls[0][1], want)
        self.assertEqual(self._stream_states([1])[1], "registered")

    async def test_concurrency_is_bounded(self):
        """The semaphore caps in-flight add_path calls regardless of fleet size."""
        self._add(*[make_camera(i) for i in range(1, 9)])

        calls: list[tuple[str, str]] = []
        lock = threading.Lock()
        active = 0
        max_active = 0

        async def slow_add_path(name, source, *, invalidate_cache=True):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            calls.append((name, source))
            await asyncio.sleep(0.05)
            with lock:
                active -= 1
            return True

        async def fake_list_paths():
            return {}

        job = CameraRegistrationJob(concurrency=2)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=fake_list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=slow_add_path):
            await job.reconcile()

        self.assertEqual(len(calls), 8 * 3)
        self.assertLessEqual(max_active, 2, "semaphore must bound concurrency")

    async def test_stream_state_committed_once_for_whole_fleet(self):
        """One DB transaction (one commit) for every camera, not one per camera."""
        self._add(*[make_camera(i) for i in range(1, 6)])

        async def fake_list_paths():
            return {}  # everything missing -> 5 cameras x 3 paths

        async def fake_add_path(name, source, *, invalidate_cache=True):
            return True

        commit_calls = 0
        original_commit = ORMSession.commit

        def counting_commit(self, *args, **kwargs):
            nonlocal commit_calls
            commit_calls += 1
            return original_commit(self, *args, **kwargs)

        commit_patcher = mock.patch.object(ORMSession, "commit", new=counting_commit)
        commit_patcher.start()
        self.addCleanup(commit_patcher.stop)

        job = CameraRegistrationJob(concurrency=8)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=fake_list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=fake_add_path):
            await job.reconcile()

        self.assertEqual(commit_calls, 1, "single commit for the fleet")
        for cid in range(1, 6):
            self.assertEqual(self._stream_states([cid])[cid], "registered")

    async def test_failed_registration_marks_error_but_continues(self):
        """One camera failing must not fail the whole sweep or stop later ones."""
        self._add(*[make_camera(i) for i in (1, 2, 3)])

        async def fake_list_paths():
            return {}

        async def flaky_add_path(name, source, *, invalidate_cache=True):
            if name == mediamtx.path_name(2):
                return False  # MediaMTX rejected this path
            return True

        job = CameraRegistrationJob(concurrency=4)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=fake_list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=flaky_add_path):
            await job.reconcile()

        states = self._stream_states([1, 2, 3])
        self.assertEqual(states[1], "registered")
        self.assertEqual(states[2], "error")
        self.assertEqual(states[3], "registered")

    async def test_disabled_camera_is_skipped(self):
        self._add(make_camera(1, enabled=True), make_camera(2, enabled=False))

        calls, list_paths, add_path = self._stub_mediamtx({})

        job = CameraRegistrationJob(concurrency=4)
        with mock.patch.object(mediamtx.mediamtx, "list_paths", new=list_paths), \
             mock.patch.object(mediamtx.mediamtx, "add_path", new=add_path):
            await job.reconcile()

        self.assertEqual(len(calls), 3, "only the enabled camera's paths")
        self.assertEqual(self._stream_states([1])[1], "registered")

    async def test_global_job_instance_is_bound_in_main(self):
        """The object wired into the lifespan is the shared job instance."""
        from app.main import registration_job as main_registration_job

        self.assertIs(main_registration_job, registration_job)
        self.assertIsInstance(registration_job, CameraRegistrationJob)


if __name__ == "__main__":
    unittest.main()
