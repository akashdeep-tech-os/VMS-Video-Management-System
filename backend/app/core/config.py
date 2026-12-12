from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Live Streaming"
    app_env: str = "development"
    app_version: str = "0.1.0"

    api_host: str = "127.0.0.1"
    api_port: int = 8000

    log_level: str = "INFO"
    log_dir: str = str(PROJECT_ROOT / "backend" / "logs")

    database_url: str = "sqlite:///" + str(PROJECT_ROOT / "backend" / "streaming.db").replace("\\", "/")

    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # --- auth / role-based access control -----------------------------------
    # HMAC secret for the HS256 access tokens. Override via AUTH_SECRET_KEY in
    # .env for anything beyond local development.
    auth_secret_key: str = "dev-only-secret-change-me"
    auth_token_ttl_seconds: int = 43200  # 12 hours

    # First-run bootstrap account (only created when the users table is empty).
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = "admin123"

    # --- Redis (shared cache / coordination across workers) ------------------
    # Fail-open: when disabled or unreachable the API keeps working using the
    # legacy in-process fallbacks. Multi-worker deployments must run Redis.
    # Use 127.0.0.1 (not "localhost"): on Windows localhost also resolves to
    # ::1, and Docker's published port is IPv4-only -> connection timeout.
    redis_url: str = "redis://127.0.0.1:6379/0"
    redis_enabled: bool = True

    # Cache TTLs (seconds)
    cache_status_ttl: int = 15        # ONVIF reachability probes (freshness window)
    cache_mediamtx_ttl: int = 10      # MediaMTX path list
    cache_system_ttl: int = 5         # psutil CPU/memory/disk
    cache_dashboard_ttl: int = 10     # dashboard aggregate responses
    cache_cameras_ttl: int = 60       # GET /cameras response
    cache_user_ttl: int = 60          # authenticated user claims

    # Background camera health monitoring: TCP probes run in a background
    # task (started with the app lifespan); API handlers only read the
    # precomputed statuses from Redis and never touch the camera network.
    status_monitor_interval: float = 15.0        # seconds between probe cycles
    status_monitor_concurrency: int = 20         # max concurrent TCP probes per cycle
    status_monitor_stagger_seconds: float = 0.1  # base spacing between probe starts
    status_monitor_jitter_seconds: float = 0.5   # random extra spacing per probe start

    mediamtx_api_url: str = "http://localhost:9997"
    mediamtx_rtsp_url: str = "rtsp://localhost:8554"
    mediamtx_rtmp_url: str = "rtmp://localhost:1935"
    mediamtx_hls_url: str = "http://localhost:8888"
    mediamtx_webrtc_url: str = "http://localhost:8889"

    # Background MediaMTX path reconciliation. Runs after the app starts serving
    # traffic so a restart never blocks the API on fleet-wide re-registration.
    media_mtx_register_concurrency: int = 16   # max concurrent add_path calls
    media_mtx_register_interval: float = 60.0  # seconds between sweeps

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
