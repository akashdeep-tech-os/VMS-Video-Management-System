from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import auth, cameras, dashboard, discovery, health, nvr, playback, system, users
from app.core import cache
from app.core.bootstrap import ensure_bootstrap_admin
from app.core.config import settings
from app.core.logging import setup_logging
from app.core.redis import close_redis, init_redis
from app.services import mediamtx
from app.services.discovery.jobs import discovery_jobs
from app.services.registration import registration_job
from app.services.status import status_monitor

setup_logging()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s v%s (%s)", settings.app_name, settings.app_version, settings.app_env)
    await init_redis()
    ensure_bootstrap_admin()
    # Re-register MediaMTX paths in the background so the app serves traffic
    # immediately instead of blocking the whole fleet on startup. The sweep
    # reconciles diffs under a concurrency cap and commits stream_state once.
    registration_job.start()
    # stream_state is rewritten by the background sweep: drop any stale
    # camera/dashboard caches now.
    await cache.invalidate_camera_caches()
    # Camera TCP health checks run in the background from here on; the
    # status/dashboard endpoints only read the precomputed results.
    status_monitor.start()
    discovery_jobs.start()
    try:
        yield
    finally:
        await discovery_jobs.stop()
        await status_monitor.stop()
        await registration_job.stop()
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
app.include_router(discovery.router, prefix="/api/v1")
app.include_router(dashboard.router, prefix="/api/v1")
app.include_router(system.router, prefix="/api/v1")
app.include_router(auth.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(users.rights_router, prefix="/api/v1")
app.include_router(playback.router, prefix="/api/v1")


@app.get("/")
def root() -> dict:
    return {"app": settings.app_name, "version": settings.app_version, "docs": "/docs"}
