from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from app.api.routes import auth, cameras, dashboard, health, nvr, playback, system, users
from app.core import cache
from app.core.bootstrap import ensure_bootstrap_admin
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import setup_logging
from app.core.redis import close_redis, init_redis
from app.models.camera import Camera
from app.services import mediamtx
from app.services.onvif import build_rtsp_url, derive_mobile_path, derive_sub_path
from app.services.status import status_monitor

setup_logging()

logger = logging.getLogger(__name__)


async def _reregister_all_cameras() -> None:
    """Re-register every enabled camera with MediaMTX on startup.

    MediaMTX forgets all dynamically-added paths when it restarts, so this
    ensures the WebRTC player pages (cam_{id} and cam_{id}_sub) exist before
    the browser tries to connect.
    """
    with SessionLocal() as db:
        cams = list(
            db.scalars(select(Camera).where(Camera.enabled == True)).all()
        )
    if not cams:
        return
    logger.info("Re-registering %d camera(s) with MediaMTX …", len(cams))
    ok_count = 0
    for cam in cams:
        source = build_rtsp_url(
            cam.ip_address, cam.rtsp_port, cam.rtsp_path,
            cam.username, cam.password,
        )
        path_name = mediamtx.path_name(cam.id)
        ok = await mediamtx.mediamtx.add_path(path_name, source)
        if ok:
            ok_count += 1

        # Register sub stream path — use dedicated sub path if configured,
        # otherwise try to derive it from the main path (e.g. Dahua subtype=0 -> 1),
        # and only fall back to the main source if no derivation is possible.
        sub_path = cam.rtsp_sub_path or derive_sub_path(cam.rtsp_path)
        if sub_path:
            sub_source = build_rtsp_url(
                cam.ip_address, cam.rtsp_port, sub_path,
                cam.username, cam.password,
            )
        else:
            sub_source = source
        await mediamtx.mediamtx.add_path(mediamtx.sub_path_name(cam.id), sub_source)

        # Register mobile stream path (e-Vision subtype=2); brands without a
        # mobile tier reuse the sub source so the MOBILE toggle never dead-ends.
        mobile_path = cam.rtsp_mobile_path or derive_mobile_path(cam.rtsp_path or sub_path)
        if mobile_path:
            mobile_source = build_rtsp_url(
                cam.ip_address, cam.rtsp_port, mobile_path,
                cam.username, cam.password,
            )
        else:
            mobile_source = sub_source
        await mediamtx.mediamtx.add_path(mediamtx.mobile_path_name(cam.id), mobile_source)

        with SessionLocal() as db:
            db_cam = db.get(Camera, cam.id)
            if db_cam:
                db_cam.stream_state = "registered" if ok else "error"
                db.commit()
    logger.info("MediaMTX re-registration done: %d/%d succeeded", ok_count, len(cams))


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s v%s (%s)", settings.app_name, settings.app_version, settings.app_env)
    await init_redis()
    ensure_bootstrap_admin()
    await _reregister_all_cameras()
    # stream_state was rewritten above: drop any stale camera/dashboard caches.
    await cache.invalidate_camera_caches()
    # Camera TCP health checks run in the background from here on; the
    # status/dashboard endpoints only read the precomputed results.
    status_monitor.start()
    yield
    await status_monitor.stop()
    await mediamtx.mediamtx.close()
    await close_redis()
    logger.info("Shutting down %s", settings.app_name)


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Live streaming platform API",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api/v1")
# Alias: probes/monitors hit GET /health directly (README lists it), but the
# router above only serves it under /api/v1 — without this it 404s.
app.include_router(health.router)
app.include_router(cameras.router, prefix="/api/v1")
app.include_router(nvr.router, prefix="/api/v1")
app.include_router(dashboard.router, prefix="/api/v1")
app.include_router(system.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(users.rights_router, prefix="/api/v1")
app.include_router(playback.router, prefix="/api/v1")


@app.get("/")
def root() -> dict:
    return {"app": settings.app_name, "version": settings.app_version, "docs": "/docs"}
