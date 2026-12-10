# Enterprise VMS Backend — Architecture, Performance & Optimization Review

**Scope reviewed:** `backend/` (FastAPI app: 39 API routes, 3 models, 4 services, 9 core modules), `docker-compose.yml`, `mediamtx.yml`, `Dockerfile`, Alembic migrations, `.env*`, `scripts/`, and the frontend API contract (for request-volume and contract-drift analysis).

**Constraints honored:** analysis only; no code written, no files changed, no dependencies added/removed.

---

## 1. Executive Summary

The existing backend is a **well-built 100-camera load-testing tool** (as `PROMPT.md` explicitly defines it) that has been extended with user/RBAC, NVR management, and RTSP playback routes. Its fundamentals are good: async event loop with blocking work offloaded via `asyncio.to_thread`, a fail-open Redis cache layer with single-flight locks, on-demand (`sourceOnDemand`) stream pulling, best-effort MediaMTX registration that never blocks camera saves, and clean modular layout (`core/ / api/ / services/ / models/ / schemas/`).

However, **it is not production-ready for an enterprise VMS at 1,000 cameras**, for reasons that fall into three groups:

1. **Security blockers (P0):** The camera, NVR, and dashboard APIs are **completely unauthenticated** (no `get_current_user` dependency on `cameras.py`, `nvr.py`, `dashboard.py`, `system.py`); `CameraRead` echoes **plaintext RTSP passwords** to any caller; RTSP credentials are **written into log files** (`mediamtx.py:145` logs the full source URL); NVR passwords travel in **query strings** (`nvr.py:508`); MediaMTX runs with **anonymous `publish/read/api/metrics` access from any IP** and its control API is published to the host; and default secrets (`AUTH_SECRET_KEY`, `admin/admin123`) ship in `docker-compose.yml`.
2. **Scalability blockers (P0/P1):** Production runs on **SQLite in a Docker volume** with a **single Uvicorn worker**; camera health checking is **request-driven** (probes fire only when an API is called, fanned out per request over the whole fleet); **startup re-registration performs ~3 sequential HTTP calls per camera inside the lifespan** (≈3,000 calls at 1,000 cameras before the app accepts traffic); several endpoints run **unbounded sequential MediaMTX loops inside one request** (`delete_nvr`, `_sync_channels`); clip export runs **unbounded, unqueued ffmpeg jobs up to 24 h long**; and no list endpoint paginates.
3. **Capability gaps:** There is **no recording, no event/alert tables, no health history, no audit log, no background scheduler of any kind, no tests, no metrics/observability stack**, and the frontend calls ~15 endpoints that do not exist (PTZ, sites/stations, `/cameras/{id}/stream`, `/dashboard/map`, …) while deriving "online" status from a field that does not exist.

**Recommended direction:** keep the **modular monolith** (it is the right shape for this stage), harden security and move the data plane to PostgreSQL, convert camera health from request-driven probing to a **background monitor writing to Redis/Postgres with push (SSE) delivery**, paginate and pre-aggregate all read APIs, put long-running work in a job queue, and only then scale the media plane (MediaMTX sharding) and consider a broker. Kafka/Kubernetes are **not justified at 1,000 cameras** and are deferred to P3 with explicit trigger conditions.

---

## 2. Current Backend Architecture Assessment

### 2.1 Structure

```
backend/app/
├── main.py            # lifespan: init Redis → bootstrap admin → re-register ALL cameras → invalidate caches
├── core/              # config (pydantic-settings), database (sync SQLAlchemy), redis (fail-open),
│                      # cache (JSON + single-flight + Lua locks), security (hand-rolled HS256 JWT + PBKDF2),
│                      # deps (auth), rbac (2 roles, 14 rights), logging (rotating 5 MB×5), bootstrap
├── api/routes/        # auth, cameras, dashboard, health, nvr, playback, system, users  (39 routes)
├── models/            # Camera, NVR, User  — ONLY 3 tables
├── schemas/           # Pydantic v2 models
└── services/          # onvif (zeep probes), mediamtx (httpx client), status (probe+cache), playback_urls
```

### 2.2 Runtime topology (docker-compose)

```
Browser ──► nginx (frontend:80) ──/api──► edge-server:8080 (1× uvicorn, SQLite volume)
Browser ──► MediaMTX :8889 WHEP (direct, anonymous auth) ──RTSP pull──► cameras/NVRs
backend ──► MediaMTX :9997 control API (published to host)
backend ──► Redis :6379 (128 MB, volatile-ttl, fail-open)
```

- **Media path never touches the backend** (correct design; browsers use WHEP directly).
- **Management path** is a single synchronous FastAPI app with sync SQLAlchemy sessions used inside `async` handlers.

### 2.3 What exists vs. what the enterprise brief expects

| Capability | Status in codebase |
|---|---|
| Camera CRUD + ONVIF probe + RTSP fallback | ✅ (`cameras.py`, `onvif.py`) |
| NVR/channel management + brand path conventions | ✅ (`nvr.py`, 562 lines) |
| RBAC (2 roles, base + per-camera rights) | ⚠️ defined, but **enforced only on `/playback` and `/users`** |
| Redis caching (status, dashboard, camera list, user claims, rate limit, playback registry) | ✅ well done, fail-open |
| Recorded playback (vendor RTSP) + clip export | ⚠️ exists; unbounded, unqueued |
| **Recording** | ❌ `mediamtx.yml: record: false`; no recording tables |
| **Events / alerts / audit / health history** | ❌ no tables, no scheduler |
| **ANPR / AI / PTZ / notifications / multi-site** | ❌ frontend pages exist, backend routes do not |
| **Tests / CI / metrics / tracing** | ❌ none (grep for `test*` → 0 files) |

This gap matters for the report: many recommendations below are **greenfield builds**, not optimizations of existing code.

---

## 3. Existing Architectural Problems (located, with evidence)

| # | Problem | Location |
|---|---|---|
| P-1 | **No authentication on camera/NVR/dashboard/system routes.** `get_current_user` is imported only in `playback.py`, `users.py`, `auth.py`. No middleware enforces auth in `main.py`. | `api/routes/cameras.py`, `nvr.py`, `dashboard.py`, `system.py` |
| P-2 | **Plaintext credential disclosure:** `CameraRead` inherits `password` from `CameraBase`; `GET /cameras` returns every camera's RTSP password (and is globally cached for 60 s). | `schemas/camera.py:9-19,57`, `cameras.py:87-97` |
| P-3 | **Credentials in logs:** `logger.info("Registered MediaMTX path %s -> %s", name, source_url)` logs `rtsp://user:pass@…`. | `services/mediamtx.py:145` |
| P-4 | **Password in query string:** `PATCH /nvrs/{id}/credentials?plainPassword=…` → lands in uvicorn/nginx access logs and browser history. | `nvr.py:508-514` |
| P-5 | **MediaMTX wide open:** `authInternalUsers: user any, ips [], permissions publish/read/api/metrics/pprof`; ports 8554/1935/8889/9997/9998 published on the host. Comment says "Lab setup… Restrict for production." | `mediamtx.yml:35-45`, `docker-compose.yml:96-104` |
| P-6 | **Default secrets ship in compose/.env:** `AUTH_SECRET_KEY:-change-this-secret-in-production`, `BOOTSTRAP_ADMIN_PASSWORD:-admin123`, `auth_secret_key` default `dev-only-secret-change-me`. No startup validation. | `docker-compose.yml:33-35`, `config.py:33,38`, `.env:11-13` |
| P-7 | **SQLite as production DB** (`sqlite:////data/streaming.db`), single writer, no WAL/busy-timeout config, no HA/backup story. | `docker-compose.yml:30`, `core/database.py` |
| P-8 | **Single Uvicorn worker** in Docker (no `--workers`); dev script uses `--reload`. | `backend/Dockerfile:26`, `scripts/start-backend.ps1:18` |
| P-9 | **Startup blocks on full fleet re-registration:** sequential `add_path` ×3 per camera + per-camera `SessionLocal`/`commit` inside `lifespan`. | `main.py:24-79` |
| P-10 | **Request-driven health probing:** `statuses()` TCP-probes every camera (semaphore 20, 2 s timeout) and `gather`s all results inside the API call; dashboard endpoints reload all cameras and re-probe on cache miss. | `services/status.py`, `dashboard.py:55-86` |
| P-11 | **Triplicated stream-registration logic** (main/sub/mobile URL building) in three places. | `main.py:38-72`, `cameras.py:28-61`, `nvr.py:174-242` |
| P-12 | **Unbounded sequential MediaMTX loops inside one HTTP request:** `delete_nvr` = 3 calls/camera (3,000 calls at 1,000 cameras); `_sync_channels` = 3 calls/channel (up to 128 channels/request). DB transaction held open across `await`s. | `nvr.py:460-477`, `nvr.py:174-242` |
| P-13 | **No pagination anywhere;** `GET /cameras` returns the whole fleet (with passwords) and is cached under **one global key**. | `cameras.py:87-97` |
| P-14 | **Clip export = unbounded background-less ffmpeg:** `subprocess.run(timeout=duration+120)` in a thread, window up to 24 h (RTSP playback is real-time → a 24 h export can occupy a thread for 24 h), no queue, no concurrency cap, no size limit. | `playback.py:332-394`, `_parse_window:205-226` |
| P-15 | **Global playback lock** `pb:global` serializes *all* start/seek/stop across workers; path-per-(user,camera,time) can orphan MediaMTX paths if a worker dies (12 h registry ceiling only). | `playback.py:146-167` |
| P-16 | **Sync SQLAlchemy sessions executed on the event loop** inside `async` endpoints; no pool sizing, no statement timeouts. | `core/database.py`, every route |
| P-17 | **Auth revocation fails open:** any Redis error → `is_token_revoked()` returns `None` → revoked token accepted during outage. Redis `maxmemory 128mb volatile-ttl` can **evict** revocation keys. | `core/cache.py:82-96`, `deps.py:73-74`, `docker-compose.yml:73-77` |
| P-18 | **Rate limiting only on `/auth/login`** (5/min per IP+user). No global rate limit, no request-size limit, no per-user API quota. | `auth.py:18-32` |
| P-19 | **NVR credential/IP change does not re-register existing channel paths** → MediaMTX keeps pulling the old source; silent stream failure until manual re-discovery. | `nvr.py:425-457, 508-524` |
| P-20 | **No background jobs at all** (grep `create_task|BackgroundTasks|apscheduler|celery|threading` → 0 matches): no health history, no retention, no cleanup, no heartbeat. | whole backend |
| P-21 | **No tests, unpinned dependencies** (`fastapi>=0.115`, etc. → non-reproducible builds), no CI. | `requirements.txt` |
| P-22 | **Plain-text rotating logs (5 MB×5 ≈ 25 MB retained), no JSON, no request IDs,** no log shipping. | `core/logging.py:22-27` |
| P-23 | **Frontend↔backend contract drift:** frontend calls `/cameras/{id}/stream`, `/cameras/onvif`, `PATCH /cameras/{id}/status|type|location`, `/devices/test-connection`, `/dashboard/map`, `/dashboard`, `/sites`, `/stations`, 7 PTZ routes — **none exist in the backend**; `CameraContext.refreshStatuses` derives online from `s.active !== false` on a payload with no `active` field → **always "online"**. | `frontend/src/api/*.js`, `CameraContext.jsx:38-48` |
| P-24 | **TLS unused:** `auto.crt`/`auto.key` exist but nothing references them; nginx listens on plain `:80`; no security headers. | `frontend/nginx.conf` |
| P-25 | **Thread-pool contention:** PBKDF2 (390 k iterations, ~100-200 ms each), TCP probes, ONVIF probes (threads that keep running after `asyncio.wait_for` cancels the await — zombie threads up to 12-26 s), and ffmpeg all share the **default `asyncio` executor (~min(32, cpu+4))**. | `auth.py:36`, `status.py:36`, `onvif.py:201-218`, `playback.py:379` |

---

## 4. Critical Performance Bottlenecks

1. **Status fan-out on the request path (P-10).** `GET /cameras/statuses`, `/dashboard/stats`, `/dashboard/summary`, `/dashboard/camera-stats` all converge on `status_service.statuses()`, which issues one Redis `GET` + potentially one TCP probe per camera and `asyncio.gather`s everything. At 1,000 cameras with a cold/flushed cache: 1,000 probes ÷ 20 concurrency × up to 2 s timeout ≈ **up to 100 s for one request**; every 15 s all keys expire simultaneously → **probe storms** (thundering herd against the camera network and against the Redis pool of 64). Dashboard latency is coupled to camera-network RTT.
2. **Startup re-registration (P-9).** 1,000 cameras × 3 sequential HTTP POSTs + 1,000 DB commits inside `lifespan` → the API accepts **no traffic** until it finishes; a slow MediaMTX (5 s timeout) turns this into tens of minutes.
3. **Request-scoped bulk loops (P-12).** `DELETE /nvrs/{id}` at 1,000 channels = 3,000 sequential HTTP calls in one request → guaranteed gateway timeout (nginx `proxy_read_timeout 300 s`) with a half-deleted state; DB transaction held open across all awaits.
4. **Blocking sync DB on the event loop (P-16).** Every list/status endpoint runs ORM loads + commits directly on the loop; SQLite `INSERT/UPDATE` takes the single-writer lock — concurrent mutations → `database is locked` errors (no busy_timeout configured).
5. **Unqueued ffmpeg exports (P-14).** A few concurrent long exports exhaust the shared thread pool → status probes, logins (PBKDF2), and probes all starve simultaneously.
6. **Polling amplification (P-23).** `CameraContext` polls `GET /cameras` every 10 s *and* every 30 s (two timers both calling `list()`), Dashboard polls `/system/health` every 5 s, Reports polls `/cameras/statuses`. Server-side caches absorb much of it (10-60 s TTLs), but each miss recomputes the full fleet; there is **no push channel** despite nginx already having an `/ws/` location.
7. **Single global cache key for the camera list.** One mutation anywhere invalidates the entire fleet payload for all workers/clients (cache stampede on the next N requests — partially mitigated by TTL but not by request coalescing on this key).
8. **`psutil.cpu_percent(interval=0.1)`** blocks a thread 100 ms per call (two endpoints) — minor but avoidable via `interval=None` non-blocking sampling.

---

## 5. Security Vulnerabilities

| Severity | Finding |
|---|---|
| **Critical** | Camera/NVR/dashboard APIs are unauthenticated — anyone who can reach the port can list, create, modify, delete cameras/NVRs, and pull all RTSP credentials (P-1). |
| **Critical** | Plaintext RTSP passwords returned in API responses (`CameraRead.password`) and cached in Redis (P-2). |
| **Critical** | Camera credentials logged in cleartext on every registration (P-3). |
| **High** | MediaMTX: anonymous `publish/read/api/metrics` from any IP; control API `:9997` and metrics `:9998` published to the host → **anyone can watch any stream, publish rogue streams, and mutate path config** (P-5). This bypasses all RBAC: `webrtc_url` values are unguessable-ish but the path naming `cam_{id}` is trivially enumerable. |
| **High** | Default/weak secrets and default admin password shipped in compose and `.env`; no fail-fast validation (P-6). |
| **High** | NVR password transmitted as a query parameter → access-log disclosure (P-4). |
| **High** | Auth revocation/rate-limit **fail open** when Redis is down; eviction-prone keys at 128 MB `volatile-ttl` (P-17). |
| **Medium** | RBAC `channel_rights` enforced **only** on playback; live-view, camera list, and status leak cross-camera data even for authenticated users (P-1, R6). |
| **Medium** | No audit trail of who viewed/exported which camera/clip (enterprise requirement for surveillance). |
| **Medium** | SSRF surface: operator-supplied IPs are TCP-probed and pulled by MediaMTX with no allow-list/private-range policy → internal network scanning pivot (acceptable on LAN tool, not in enterprise). |
| **Medium** | No TLS (P-24), no global rate limiting (P-18), no security headers, no request body size caps, Swagger `/docs` exposed in production. |
| **Low** | Unpinned dependencies (supply-chain drift), PBKDF2 is fine but no password policy/lockout beyond login rate limit. |

---

## 6. Scalability Limitations (why 1,000 → 10,000 fails as-is)

1. **Data plane:** SQLite single-writer + single worker; no connection pooling to speak of; no partitioning/retention because **no event tables exist** — the moment health history/alerts are added, this DB cannot take the write volume.
2. **Control plane:** status checks are O(fleet) **per request**; with 10,000 cameras a single `/cameras/statuses` response is ~10 k objects (multi-MB) and 10 k Redis round-trips (serial ≈ 0.5-1 s) unless pipelined/hashed.
3. **Media plane:** one MediaMTX instance, no sharding/failover; `paths: all_others` config model + per-camera `replace` calls make path config O(3×cameras); no stream-auth integration; recording disabled entirely.
4. **Process model:** one uvicorn worker → one event loop for API + probe orchestration + MediaMTX client; no horizontal scaling path (no LB, stateful startup sweep assumes single instance — **multiple instances would race on re-registration**).
5. **No backpressure:** no job queue, no concurrency limits on exports/discovery, no circuit breakers on camera networks — one dead subnet (2 s × 13 RTSP fallback paths = 26 s per camera) can wedge the shared thread pool.
6. **No horizontal data model for multi-site:** org/site columns were **dropped** by migration `f6a7b8c9d0e1` while the frontend still calls `/sites`/`/stations`.

**Capacity distinction (as requested):**

| Mode | What it actually costs | Current support |
|---|---|---|
| **1,000 registered cameras** (management only) | Metadata rows (~1 MB total) + background health probes (1 per camera per 30-60 s) + occasional CRUD | ✅ achievable after P0/P1 fixes |
| **1,000 cameras recorded simultaneously** | ~1.5-8 Gbps aggregate ingest + 15-70 TB/day storage + indexing/retention pipeline | ❌ not implemented at all (`record: false`) |
| **1,000 concurrent live streams** | ~0.5-2 Gbps egress (substreams) + WebRTC/SRTP CPU on MediaMTX + viewer-side decode | ⚠️ single untested MediaMTX; must be benchmarked, then sharded |

---

## 7. Recommended Production Architecture

**Shape: modular monolith (management plane) + separate media plane + background workers — not microservices.**

```
                        ┌─────────────────────────────────────────────┐
   Operators ──HTTPS──► │  Nginx (TLS, rate limit, security headers)  │
                        │   /api/* ──────► API tier (stateless)      │
                        │   /ws,/sse ────► push hub                  │
                        └───────────┬─────────────────────────────────┘
                                    │
        ┌───────────────────────────┼──────────────────────────────┐
        │  API tier: 2-4 × uvicorn workers (FastAPI, modular monolith) │
        │  modules: auth │ cameras │ nvrs │ streams │ playback │ admin │
        │  + job table (discovery, export, re-registration)             │
        └──────┬─────────────────┬─────────────────┬─────────────┘
               │                 │                 │
        ┌──────▼──────┐   ┌──────▼──────┐   ┌──────▼──────────┐
        │ PostgreSQL  │   │    Redis    │   │  Job runner     │
        │ primary +   │   │ cache+state │   │ (in-proc worker │
        │ read replica│   │ +pub/sub    │   │  or separate)   │
        └─────────────┘   └──────┬──────┘   └──────────────────┘
                                 │ status-change events (Streams)
        ┌────────────────────────▼───────────────────────────────────┐
        │ Media plane (separate host(s)): MediaMTX ×N (sharded by     │
        │ path), internal-only API, RTSP/WebRTC, optional recording   │
        └───────────────────────────┬────────────────────────────────┘
                                    │ RTSP (pull, on-demand)
                     ┌──────────────┼──────────────┐
                  Cameras         NVRs/DVRs      (future: GPU transcode)
```

**Key changes vs. today:** auth enforced at the edge for every route; credentials encrypted and never echoed/logged; health monitoring moved into a **background loop** (leader-elected via Redis lock) that writes state; API reads *precomputed state* instead of probing; long operations become **jobs**; PostgreSQL replaces SQLite; MediaMTX moves off the API host, gets real auth and is sharded when benchmarks say so; SSE/WebSocket replaces polling.

---

## 8. Current vs. Proposed Architecture

| Dimension | Current | Proposed |
|---|---|---|
| Auth | Only `/playback`, `/users` | Every route; camera-level rights enforced on stream URLs too |
| Credentials | Plaintext in DB, API, logs, query strings | Encrypted at rest, never returned, body-only transmission |
| DB | SQLite, 3 tables, single writer | PostgreSQL primary+replica, partitioned event tables, PgBouncer |
| Workers | 1 uvicorn | N stateless API workers + job runner, behind nginx |
| Health checks | On request, O(fleet), probe storms | Background monitor (staggered, jittered), API reads state, push on change |
| Startup | Blocking per-camera re-registration sweep | Non-blocking, bounded-concurrency job; app serves immediately |
| Long ops (discovery, export, bulk delete) | Inline in request | Job table + worker + status polling/SSE |
| Read APIs | Full-fleet payloads, single cache keys | Paginated, filtered, pre-aggregated, ETag/short-TTL |
| Status delivery | Client polling (10-30 s) | SSE/WebSocket push + slow fallback polling |
| Media | 1 MediaMTX, anonymous auth, published control API | Internal-only MediaMTX ×N, auth, recorded path policy, benchmarked sharding |
| Events | None | Redis Streams now; broker (NATS/Kafka) only on trigger conditions |
| Observability | Rotating text logs only | JSON logs + Prometheus/Grafana + alerting + optional OTel |
| Deployment | One compose stack, no limits/healthchecks | Compose (on-prem) with limits/healthchecks/backups; CI/CD; K8s only if multi-site |

---

## 9. Recommended Technology Stack (with justification)

| Layer | Recommendation | Why (grounded in this repo) |
|---|---|---|
| API framework | **Keep FastAPI + Uvicorn** | Already async, dependency injection works, performance adequate; no reason to change |
| ORM/driver | **SQLAlchemy 2.0 + asyncpg (async)** | Removes event-loop blocking (P-16); same ORM/models, migration is mechanical |
| Database | **PostgreSQL 16** (primary + 1 replica when analytics grow) | SQLite cannot do concurrent writes, replication, partitioning, or HA (P-7). Alembic already in place |
| Cache/state | **Keep Redis** (existing usage is mostly exemplary) | Status cache, single-flight, locks, revocation, rate limits already built; add Streams for events; raise memory + protect auth keys |
| Media server | **Keep MediaMTX** (v1.19.3) | On-demand pull, WHEP, metrics endpoint already integrated; correct choice at this scale — fix auth/ops, don't replace |
| Background work | **Postgres job table + in-process worker first** (skip Celery/broker until P3 triggers) | Zero new infrastructure; the only long ops are discovery/export/re-registration |
| Push | **SSE (or WS) from API tier** via Redis pub/sub | nginx already has `/ws/`; kills 10 s polling for status |
| Reverse proxy | **Keep nginx** — add TLS, rate limits, headers | Already proxies `/api`; minimal change |
| Metrics | **Prometheus + Grafana + Alertmanager** (node/postgres/redis exporters + MediaMTX `:9998`) | Industry standard, cheap, MediaMTX already exposes metrics |
| Logging | **JSON logs (structlog) → Loki/ELK later** | `logging.py` is already centralized; only format/handlers change |
| Tracing | **OpenTelemetry — P3** | Not justified before metrics exist |
| Broker | **Redis Streams now → NATS JetStream (P2/P3) → Kafka only at 10 k + analytics** | See §12 decision matrix; Kafka ops cost is unjustified for 1,000 cameras |
| Orchestration | **Docker Compose for on-prem single-site; Kubernetes only for multi-site/HA (P3)** | Current stack is 4 containers; K8s adds cost without benefit until then |
| AI/GPU | Only when ANPR/face features are actually built (currently frontend-only) | No backend AI code exists — do not provision GPU speculatively |

---

## 10. Architecture & Data-Flow Diagrams

**Current write path (camera add):**

```
POST /cameras ─► _assert_endpoint_free (full scan) ─► INSERT ─► commit
             ─► ONVIF probe (to_thread, ≤10-26 s) ─► 3× MediaMTX POST (sequential)
             ─► UPDATE stream_state ─► commit ─► invalidate 4 cache keys
```

*(Note: `POST /cameras` in `cameras.py` does **not** probe ONVIF — probe only happens on `POST /cameras/onvif`… which the frontend calls but the backend does not implement. Another contract-drift item.)*

**Current read path (dashboard):**

```
GET /dashboard/stats ─► miss? ─► SELECT * FROM cameras ─► for each camera: Redis GET → maybe TCP probe (20 at a time)
                                   ─► MediaMTX /v3/paths/list (cached 10 s) ─► psutil (thread, 100 ms)
                                   ─► compute + SET 10 s TTL ─► respond
```

**Proposed read path:**

```
Background monitor (every 15-30 s, jittered, leader-elected):
   sharded probe batches → Redis hash vms:status (MGET/pipeline) → diff → publish status-change
   → upsert health history (Postgres, partitioned, retained 30-90 d)

GET /dashboard/stats ─► Redis precomputed aggregate (refreshed by monitor, 5-10 s) ─► respond (<10 ms)
GET /cameras?page&filters ─► paginated SELECT (indexed) ─► per-camera status from hash (1 pipeline)
SSE /cameras/stream ─► Redis pub/sub ─► event to that client (only on change)
```

---

## 11. Database Optimization Strategy

**Phase A — migrate to PostgreSQL (P0):**

- Keep the three models; add `password_encrypted` (bytea), drop plaintext columns after backfill.
- Connection pooling: SQLAlchemy async pool (pool_size 10/overflow 20 per worker) + **PgBouncer** if workers > 4; `pool_pre_ping` already on.
- `statement_timeout=5s`, `idle_in_transaction_session_timeout`, WAL on, `synchronous_commit` default; nightly `pg_dump` + WAL archiving (RPO ≤ 5 min).

**Phase B — schema for enterprise scale (P1/P2),** new tables (none exist today):

```
camera_health   (camera_id, ts, onvif_ok, stream_ok, reason)  PARTITION BY RANGE (ts) — 1-day/1-week partitions
camera_events   (id, camera_id, type[online|offline|error|reconnect], ts, meta jsonb)  partitioned
audit_log       (id, actor_id, action, target, ip, ts, meta)   partitioned, append-only
recordings      (camera_id, start_ts, end_ts, path, bytes, integrity, storage_node)  — when recording ships
jobs            (id, type, payload, state, attempts, run_at, locked_by, locked_at)
users/cameras/nvrs — as today, plus indexes
```

- **Indexes to add:** `cameras(enabled)`, `cameras(nvr_id)`, `cameras(updated_at)`; partial index `WHERE enabled`; `camera_health(camera_id, ts DESC)`; BRIN on time columns.
- **N+1:** none found in current list endpoints (good) — keep the pattern; forbid per-row queries in review (the one risk is `_brand_hints` per camera in playback loops).
- **Pagination:** cursor-based (`WHERE id > ? ORDER BY id LIMIT 50`) for `/cameras`, `/nvrs/{id}/channels`, `/users`; bounded `limit ≤ 500`.
- **Bulk ops:** channel discovery uses `executemany`/COPY-style upserts instead of flush-per-row; health history written in batches (100-500 rows/statement).
- **Read/write split:** dashboard aggregates + history reads go to the replica once it exists; API CRUD stays on primary.
- **Retention:** partition drop (not DELETE) for health/events ≥ 90 days; audit log retained 1+ year (compliance); job rows purged daily.
- **Millions of rows:** with partitioning + indexes above, a `camera_health` table at 1,000 cams × 2 samples/min ≈ **2.9 M rows/month** — trivial for Postgres with daily partitions; queries always bound by `(camera_id, ts)`.

---

## 12. Caching & Event-Processing Strategy

**Keep in Redis (already there — confirm and harden):** status cache, MediaMTX path list, system stats, dashboard responses, camera list, user claims, token revocation, login rate window, playback registry, distributed locks. *This is a well-designed cache layer; do not add Redis where it isn't needed (no Redis for credentials, no Redis as source of truth).*

**Add:**

1. **Precomputed dashboard aggregates** written by the background monitor (`vms:agg:dashboard:*`) — API never fans out per camera (fixes bottleneck #1).
2. **Status stored as one Redis hash** (`HGETALL`/`HMGET` pipelined) instead of N string keys → 10 k cameras = 1 round trip instead of 10 k.
3. **`vms:events:status` Redis Stream** for online/offline transitions → SSE hub → UI push; replay via `XREVRANGE` for reconnecting clients.
4. **Rate limiting** for all write endpoints + per-user API quota (fixed-window counter already implemented in `incr_with_ttl` — reuse).
5. **Stampede protection:** `get_or_compute` already implements single-flight — extend it to the camera-list key and dashboard keys (currently plain `get_json`/`set_json` there).
6. **Protect auth keys:** raise `maxmemory` (≥ 512 MB-1 GB), use `allkeys-lru` **only if** auth keys move to a dedicated DB/instance, or keep `volatile-ttl` but ensure revocation keys are never the evicted set (separate Redis DB for security state).

**What stays in PostgreSQL:** users, cameras, NVRs, health history, events, audit, recordings, jobs — everything that must survive a Redis flush.

**Event-driven architecture decision (explicit answer to §6):**

| Stage | Justification |
|---|---|
| **Now (≤1,000 cams)** | ❌ No Kafka/RabbitMQ. Events are only camera status transitions — Redis Streams + SSE covers it with zero new infra. |
| **When recording + alerts ship (P2)** | ✅ **NATS JetStream** (or RabbitMQ if team prefers AMQP): durable, dead-letter queues, retries, low ops burden — justified once there are consumers that can miss messages (export workers, notification senders, webhook delivery). |
| **10,000 cams + AI/ANPR analytics + multi-site fan-in (P3)** | ✅ Consider **Kafka** only if you need long retention, replayable event log, or many heterogeneous consumers. Trigger: > 50 k events/s or analytics team requiring log replay. |

Idempotency design when the time comes: every event carries `event_id` (ULID) + `produced_at`; consumers dedupe on a Redis `SETNX` window (10 min) or an `event_id` unique index; retries with exponential backoff + jitter; DLQ after 5 attempts with alerting.

---

## 13. Streaming & Recording Optimization Strategy

**Streaming (live):**

- ✅ Keep: `sourceOnDemand: true` (idle cameras cost nothing), `rtspTransport: tcp`, 3 s on-demand start, substream-first profile selection, browser-direct WHEP (backend never relays).
- **Auth (P0):** replace `authInternalUsers: any` with internal-only API users (`ips: [backend/host subnet]`), move `:9997/:9998` off published ports; for viewer authorization either (a) MediaMTX auth hooks calling the backend, or (b) **signed WHEP token** (short-lived HMAC path token issued by backend per camera+right, passed as query/header). Channel-rights enforcement must apply to live view, not just playback.
- **Multiple viewers, one camera:** MediaMTX already shares one upstream pull per path — document & test; ensure main/sub/mobile tiers don't triple upstream pulls when viewers mix tiers (consider dropping the eager `*_mob` registration except for e-Vision).
- **Recovery:** MediaMTX reconnects upstream automatically; backend should monitor `paths/list` for `available=false` streaks → emit event (background monitor), not wait for a viewer to notice.
- **Scaling:** benchmark first; shard by `cam_{id}` hash across N MediaMTX instances (path name → instance via backend-issued URL or an nginx `map`), because MediaMTX has no native cluster. Failover: two instances per shard with registration on both (paths are config-only, cheap to duplicate).
- **Transcoding:** none needed if cameras are H.264; WebRTC H.265 support is inconsistent → if the fleet is H.265, add **selective** NVENC transcode tier (only for viewers needing it), sized by benchmark — do not provision GPU speculatively.
- **Bandwidth:** substream default for grids (already), main stream only on single-tile zoom (frontend), no HLS (already disabled).

**Recording (does not exist today — build it in P2/P3):**

- Decision: **hybrid** — (1) keep NVR-side recording as source of truth for long retention (already leveraged by `/playback` vendor RTSP URLs), (2) add VMS-side recording for cameras without NVRs via MediaMTX `record: yes` (segmented fMP4, per-path) or a dedicated recorder service if you need per-camera retention policies, motion flags, and integrity checks.
- Index every recording segment into `recordings` table (camera, start, end, bytes, path, checksum) → enables timeline UI, retention sweeps, and export without scanning disks.
- Retention: per-camera policy → delete segments + partition drop; disk watermark alerts at 70/85/95 %; storage failure detection via per-node heartbeat; never let recording write to the DB host disk.
- **Isolation:** recording I/O, playback exports, and ffmpeg jobs run on the media host / job runner — never on the API event loop (fix P-14 with a queue, max 1-2 concurrent exports, duration cap, and progress via job status).

---

## 14. Hardware & Infrastructure Requirements

**All figures are planning estimates under stated assumptions — they must be validated by the load-test program (§18, R30) before being treated as capacity claims.**

**Assumptions:** substream 720p H.264 ≈ 1.5-2 Mbps; main 1080p ≈ 4-8 Mbps; 1 viewer per distinct camera unless noted; health probe every 30 s background; recording = substream continuous where enabled; retention 30 days.

| Tier | Cameras (manage) | Concurrent live views | Recording | API tier (CPU/RAM) | DB | Redis | Media plane | Storage (30 d, continuous substream) |
|---|---|---|---|---|---|---|---|---|
| T1 | 100 | 25 | none | 2 vCPU / 2 GB | PG: 2 vCPU / 4 GB | 256 MB | 1 × MediaMTX (shared host OK) | — |
| T2 | 500 | 100 | none | 4 vCPU / 4 GB (2 workers) | 4 vCPU / 8 GB | 512 MB | 1 × MediaMTX (dedicated host) | — |
| T3 | **1,000** | 250 | 300 cams | 8 vCPU / 8 GB (4 workers) | 8 vCPU / 16 GB + replica | 1-2 GB | 2 × MediaMTX sharded | 300 × 1.6 TB/mo ≈ **~4.7 TB** (1,000 cams ≈ **15.7 TB/mo** → ~470 TB/30 d) |
| T4 | 5,000 | 1,000 | 1,000 cams | 16-32 vCPU / 32 GB | 16 vCPU / 64 GB, replica + PgBouncer | 4-8 GB | 4-8 × MediaMTX + LB | ~157 TB/mo (substream) — object/NAS tiering required |
| T5 | 10,000 | 2,000+ | as sold | 2× API hosts (32 vCPU) | 32 vCPU / 128 GB + replica | 8-16 GB HA | 8-16 × MediaMTX, geo-sharded | ~314 TB/mo — S3/NAS + tiering |

**Other resources:**

- **Egress bandwidth** ≈ concurrent views × avg bitrate: 250 × 2 Mbps = **500 Mbps**; 1,000 × 2 Mbps = **2 Gbps** (network gear must be sized for this, not for camera count).
- **Ingest (recording)** ≈ R × bitrate: 1,000 × 1.6 Mbps ≈ **1.6 Gbps** to storage.
- **GPU:** none for streaming (WebRTC passthrough). Needed only if H.265→H.264 transcode or AI analytics are activated — budget separately after benchmark (P3).
- **Concurrent users:** each open dashboard tab ≈ 6-12 req/min (5-30 s polls) → 100 tabs ≈ 10 req/s — trivial after caching; SSE removes this entirely.

---

## 15. Performance & Reliability Targets (SLOs to test against)

| Target | SLO |
|---|---|
| API latency (cached reads, p95) | < 100 ms |
| API latency (DB reads, p95) | < 300 ms |
| Status freshness (per camera) | ≤ 30 s (background), pushed on change |
| Availability (API tier, monthly) | ≥ 99.5 % (single-site), ≥ 99.9 % (HA phase) |
| Startup to serving | < 30 s regardless of fleet size (re-registration async) |
| Single camera/NVR failure blast radius | 0 impact on API or other streams |
| Redis outage | API continues read-only-freshness-degraded; **auth checks stay correct** (after R6 fix) |
| DB failover / recovery | RPO ≤ 5 min, RTO ≤ 15 min |
| Graceful shutdown | in-flight requests drained ≤ 30 s; no orphan MediaMTX paths |
| Error rate | < 0.5 % 5xx (excluding deliberate 4xx) |

---

## 16. Risk Assessment

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Unauthenticated API exploited (P-1) | High (LAN tools get exposed) | Critical | R1 (P0) immediately |
| Credential leak via logs/API/DB | High (already happening) | Critical | R2 (P0) |
| SQLite lock/corruption under load | Medium-High | High | R5 (P0) |
| Startup sweep wedges service after MediaMTX restart | Medium | High | R8 (P1) |
| Thread-pool starvation (ffmpeg + probes + PBKDF2) | Medium | High | R9 + dedicated executors (P1) |
| Migration breaks frontend contract (already drifted) | High | Medium | R18 contract tests (P1) |
| Over-engineering (Kafka/K8s too early) | Medium | Medium cost | Explicit trigger conditions (§12, P3 only) |
| Capacity assumptions wrong | High | Planning | R30 load tests before procurement |
| MediaMTX single point of failure | Medium | High (viewing) | R27 sharding + dual registration |
| Dependency drift breaks deploys | Medium | Medium | R14 pinning + CI |

---

## 17. Estimated Implementation Complexity

| Priority | Count | Est. effort (one experienced engineer) |
|---|---|---|
| P0 | 6 | **3-5 weeks** total (R1 auth wiring ~3-5 d, R2 credentials ~4-6 d, R3 MediaMTX ~2-3 d, R4 secrets ~1-2 d, R5 Postgres ~1-2 wk incl. test pass, R6 stream auth ~3-4 d) |
| P1 | 12 | **6-10 weeks** (largest: R7 background monitor 1-1.5 wk, R10 job system 1-1.5 wk, R14 test harness 1-2 wk, R18 frontend alignment 1-1.5 wk) |
| P2 | 11 | **8-14 weeks** (largest: R23 async DB 1 wk, R27 media scaling 1-2 wk, R28 observability 1 wk, R30 testing program continuous) |
| P3 | 4 | **scoped per initiative** (recording platform 6-12 wk, broker migration 2-4 wk, multi-site/HA 4-8 wk) |

Complexity legend: **S** ≤ 3 d, **M** ≤ 2 wk, **L** ≤ 6 wk, **XL** > 6 wk.

---

## 18. Prioritized Improvement Roadmap — Full Recommendation Register

Format per recommendation: **Problem → Why → Where → Impact → Recommendation → Pros/Cons → Complexity → If not implemented → Validation → Benefit.**

### P0 — Critical production blockers

**R1 — Enforce authentication & authorization on every route [S-M]**

- *Problem:* Camera/NVR/dashboard/system endpoints have no `get_current_user` dependency. *Why:* RBAC was built later and only wired into `/playback` and `/users`; no global auth middleware exists. *Where:* `cameras.py` (all 9 routes), `nvr.py` (9), `dashboard.py` (3), `system.py`, `cameras/tree`, plus `main.py` (no middleware).
- *Impact:* unauthenticated full control of the system and disclosure of every RTSP credential.
- *Recommendation:* add `Depends(get_current_user)` (or router-level dependency) to all non-`/auth` routes; add a final `401` catch-all for unknown API paths; keep `/health` unauthenticated but move deep checks behind auth.
- *Pros:* small, immediate. *Cons:* breaks any script using the API without a token (document migration). *Complexity:* S-M (3-5 d incl. regression pass).
- *If not implemented:* any network-reachable actor owns the VMS. *Validation:* automated auth-matrix test (each route × {anonymous, user, admin, wrong-camera-right}) expecting 401/403.
- *Benefit:* closes the largest hole with the least code.

**R2 — Eliminate credential exposure (API echo, logs, query strings, plaintext storage) [M]**

- *Problem:* passwords returned by `GET /cameras` (`CameraRead` ⊃ `password`), logged in `mediamtx.py:145`, sent as `?plainPassword=` (`nvr.py:508`), stored plaintext (`models/camera.py:12-14` docstring says "on purpose").
- *Why:* schema inheritance + LAN-tool assumptions. *Where:* `schemas/camera.py`, `models/camera.py`, `models/nvr.py`, `services/mediamtx.py:145`, `nvr.py:508-524`.
- *Impact:* credential compromise = full fleet takeover; logs are usually shipped to less-protected systems.
- *Recommendation:* (a) split response schemas — never include `password`; (b) log path name only; (c) move credentials to request bodies; (d) encrypt at rest with an envelope key (Fernet/AES-GCM via `AUTH_SECRET_KEY`-derived or KMS key), decrypt only when building RTSP URLs; (e) key rotation plan.
- *Pros:* defense in depth; MediaMTX still gets plaintext at pull time (it must). *Cons:* one-time migration of stored rows; key management becomes a dependency. *Complexity:* M (4-6 d).
- *If not implemented:* P0 exposure remains even with R1 (logs, DB dumps). *Validation:* grep-based CI rule (no `password` in response schemas, no `source_url` in log calls), pentest re-run.
- *Benefit:* enterprise-grade credential hygiene.

**R3 — Harden MediaMTX (auth, port exposure, network isolation) [S-M]**

- *Problem:* `authInternalUsers: any` grants publish/read/api/metrics/pprof to all IPs; `:9997/:9998/:8554/:1935/:8889` published on the host. *Why:* lab convenience, documented in `mediamtx.yml:29-34`.
- *Where:* `mediamtx.yml`, `docker-compose.yml:95-104`.
- *Impact:* stream theft, rogue publishing, control-API abuse; bypasses all RBAC.
- *Recommendation:* internal API users restricted to backend subnet; publish only `:8889` (+ UDP media ports) externally; RTSP/RTMP internal-only; issue short-lived signed viewer tokens (R6); disable `pprof/metrics` externally.
- *Pros:* immediate, no code. *Cons:* breaks direct `curl` debugging workflows (adjust tooling). *Complexity:* S-M (2-3 d + test).
- *If not implemented:* anyone on the network watches/controls all video. *Validation:* negative tests from an external host for every port; WHEP without token → 401.
- *Benefit:* closes the video-plane bypass of RBAC.

**R4 — Secrets management & fail-fast configuration [S]**

- *Problem:* `AUTH_SECRET_KEY` defaults (`config.py:33`, compose line 33), bootstrap `admin/admin123` defaults (`.env:13`), no validation. *Where:* `core/config.py`, `docker-compose.yml`, `bootstrap.py`.
- *Impact:* token forgery, trivially guessable admin login in any deploy that forgets `.env`.
- *Recommendation:* refuse to start in `APP_ENV=production` when secret/default password is unchanged or low-entropy; inject via Docker/K8s secrets or an external manager; force password change on first login; rotate `AUTH_SECRET_KEY` procedure documented.
- *Pros:* cheap insurance. *Cons:* slightly more deploy friction. *Complexity:* S (1-2 d).
- *If not implemented:* silent insecure deploys. *Validation:* boot test with defaults in production mode must fail.
- *Benefit:* eliminates "default credential" class of incidents.

**R5 — Replace SQLite with PostgreSQL [M]**

- *Problem:* `DATABASE_URL=sqlite:////data/streaming.db` in compose; `core/database.py` has SQLite-only `check_same_thread`; no WAL/busy-timeout; single-writer; no replication/backup story. *Why:* tool origins ("SQLite is fine" — `PROMPT.md`).
- *Impact:* write lock contention as soon as >1 worker or health/event tables land; file corruption risk on volume; blocks HA.
- *Recommendation:* PostgreSQL 16 + async driver (pair with R23), Alembic migration of 3 tables, `pg_dump` backups, connection pooling.
- *Pros:* concurrency, partitioning, replication, ecosystem. *Cons:* one more service to operate; migration testing needed. *Complexity:* M (1-2 wk).
- *If not implemented:* every P2 write-heavy feature (health history, events, audit) hits a wall; multi-worker unsafe. *Validation:* concurrent-writer stress test (50 writers × 5 min, zero lock errors), backup/restore drill.
- *Benefit:* foundation for everything else.

**R6 — Per-camera authorization for live streaming [M]**

- *Problem:* `channel_rights` enforced only in `playback._assert_can_play`; `CameraRead.webrtc_url` handed to any authenticated user; MediaMTX open (R3). *Where:* `schemas/camera.py:76-96`, `deps.py`, `mediamtx.yml`.
- *Impact:* a user restricted to camera 7 can watch camera 8's stream.
- *Recommendation:* signed per-path viewer tokens minted after a rights check (or MediaMTX auth hook calling the backend), applied to WHEP; also filter `/cameras` responses by rights.
- *Pros:* completes the RBAC story. *Cons:* token plumbing in frontend player + MediaMTX auth integration. *Complexity:* M (3-4 d).
- *If not implemented:* RBAC is cosmetic for surveillance data. *Validation:* rights-matrix WHEP tests.
- *Benefit:* camera-level isolation actually holds.

### P1 — High-priority improvements

**R7 — Background camera health monitor (decouple probing from requests) [M-L]**

- *Problem:* `status_service.statuses()` probes on demand inside API calls; synchronized 15 s expiry → probe storms; no history, no heartbeat, no offline alerts. *Why:* no scheduler exists anywhere (grep confirmed). *Where:* `services/status.py`, `dashboard.py`, `cameras.py:100-103`.
- *Impact:* dashboard latency coupled to network RTT; up to ~100 s worst-case cold request; zero observability of uptime.
- *Recommendation:* asyncio loop (leader-elected via existing Redis lock) probing staggered/jittered batches, writing to Redis hash + `camera_health` table; API reads state only; emit status-change events; per-camera backoff on repeated failures (exponential, capped) to stop hammering dead devices.
- *Pros:* stable latency, history enables uptime %, alerts, and capacity insight. *Cons:* state freshness bounded by interval; one more long-running task to manage. *Complexity:* M-L (1-1.5 wk).
- *If not implemented:* API remains O(fleet) per request; no offline alerting ever. *Validation:* load test with 1,000 fake cameras — dashboard p95 < 100 ms regardless of probe phase; kill 100 cameras → offline detected ≤ 60 s, zero API impact.
- *Benefit:* fixes the #1 performance bottleneck and unlocks monitoring.

**R8 — Move startup re-registration out of the lifespan [S-M]**

- *Problem:* `_reregister_all_cameras()` runs sequential 3× HTTP calls + per-camera commit per camera before serving. *Where:* `main.py:24-89`.
- *Impact:* at 1,000 cameras ≈ 3,000 calls → minutes-to-tens-of-minutes of downtime on every backend restart; blocks container healthchecks.
- *Recommendation:* accept traffic immediately; run the sweep as a bounded-concurrency job (e.g., 16 in flight) with progress logging; skip when MediaMTX already has paths (reconcile diff instead of replace-all).
- *Pros:* fast boot, idempotent reconcile is also cheaper. *Cons:* brief window where streams aren't registered (frontend already handles 404 with backoff). *Complexity:* S-M (2-4 d).
- *If not implemented:* every deploy/restart is a fleet-wide outage window. *Validation:* boot with 1,000 fake cameras, measure time-to-first-200 vs time-to-full-registration.
- *Benefit:* restarts become non-events.

**R9 — Bound and queue ffmpeg clip exports [S-M]**

- *Problem:* `subprocess.run(timeout=duration+120)` unqueued; window up to 24 h (real-time RTSP pull → thread occupied for hours); shared thread pool. *Where:* `playback.py:332-394`, `_parse_window`.
- *Impact:* thread-pool starvation → cascading failures (probes, logins); disk fill; DoS by authenticated user.
- *Recommendation:* job table + runner with concurrency 1-2, hard duration cap (e.g., 1 h/request or chunked), output size cap, temp-dir quota, progress/status endpoint, cleanup sweep for orphans.
- *Pros:* predictable resources, better UX (async download). *Cons:* download becomes async flow (frontend change). *Complexity:* S-M (3-5 d).
- *If not implemented:* trivial to wedge the API. *Validation:* 10 concurrent 6 h export requests → API p95 stays green, queue drains, no temp leak.
- *Benefit:* removes a DoS/self-inflicted outage path.

**R10 — Convert long request-scoped loops to background jobs [M]**

- *Problem:* `delete_nvr` (3 calls/camera sequentially) and `_sync_channels` (3 calls/channel) run inside one request with the transaction open across awaits. *Where:* `nvr.py:460-477`, `nvr.py:174-242`, also startup R8.
- *Impact:* gateway timeouts at 300 s, partial-failure states, DB locks held for minutes.
- *Recommendation:* POST returns `202 {job_id}`; worker performs MediaMTX calls with bounded concurrency and its own short transactions; client polls job status (or SSE).
- *Pros:* consistent pattern for discovery, bulk delete, export, re-registration. *Cons:* frontend must handle async results. *Complexity:* M (1-1.5 wk — includes the job runner used by R9).
- *If not implemented:* NVR operations break at ~100+ channels. *Validation:* delete a 256-channel NVR → API responds < 1 s, job completes, zero orphan paths.
- *Benefit:* makes bulk operations scale-independent.

**R11 — Remove blocking DB work from the event loop + pooling config [M]**

- *Problem:* sync `Session` used inside `async` routes; no pool sizing/timeouts. *Where:* `core/database.py`, all routes.
- *Impact:* event-loop stalls under load; lock errors on SQLite today, pool exhaustion on PG tomorrow.
- *Recommendation:* async engine + `asyncpg` (mechanical route change), pool sizes per worker, statement timeouts; alternatively short-term: run sync sessions via `to_thread` — but async is the right end state. *Pair with R5.*
- *Pros:* scales with workers. *Cons:* dependency + migration churn. *Complexity:* M (1 wk).
- *If not implemented:* latency spikes under concurrency. *Validation:* 500 rps mixed workload, p95 < 300 ms, no event-loop lag > 100 ms.
- *Benefit:* predictable API performance.

**R12 — Pagination, filtering, and cache-key granularity [S-M]**

- *Problem:* full-fleet responses; single global `KEY_CAMERAS_LIST` invalidated by any mutation; no `limit`. *Where:* `cameras.py:87-97`, `users.py:93`, `nvr.py:480`.
- *Impact:* multi-MB payloads at 10 k cameras; cache stampede after mutations; unbounded memory in Redis JSON blobs.
- *Recommendation:* `?limit=&cursor=&enabled=&q=` with server cap 500; per-page keys or no list cache (cheap indexed query anyway); ETag support.
- *Pros:* payload and memory bounded. *Cons:* frontend must handle paging (R18 anyway). *Complexity:* S-M (3-5 d).
- *If not implemented:* response size grows linearly with fleet. *Validation:* payload size and p95 at 10 k synthetic rows.
- *Benefit:* O(1) response size independent of fleet size.

**R13 — Propagate NVR connection changes to registered paths [S]**

- *Problem:* `PATCH /nvrs/{id}` and `/credentials` update the DB but never re-register channel MediaMTX paths. *Where:* `nvr.py:425-457, 508-524`.
- *Impact:* silent stream outage after credential/IP rotation — the exact scenario enterprise fleets hit during password rotations.
- *Recommendation:* detect connection-field changes → enqueue re-registration job for owned channels (reuse R10/R8 reconcile helper — also deduplicates the triplicated logic, P-11).
- *Pros:* correctness + code de-duplication. *Cons:* needs the job runner. *Complexity:* S (2-3 d).
- *If not implemented:* operators must manually re-discover after every credential change. *Validation:* change NVR password → all channels stream again ≤ 60 s.
- *Benefit:* removes a whole class of silent failures.

**R14 — Tests, dependency pinning, CI [M]**

- *Problem:* zero tests; `requirements.txt` all `>=` (non-reproducible); no CI; `dist/` and `__pycache__` hygiene aside, no pipeline exists. *Where:* `backend/requirements.txt`, repo root.
- *Impact:* every refactor (incl. this roadmap) is risky; supply-chain drift.
- *Recommendation:* pin with hashes (`pip-tools`/`uv`), contract tests (route × role × expected status — directly guards R1/R18), unit tests for `onvif` URL derivation/playback URL builders (pure functions, cheap wins), integration test with fake cameras (existing `start-fake-cameras.ps1` + `whep-smoke-test.mjs`), GitHub Actions/other CI on PR.
- *Pros:* makes all other work safe. *Cons:* ongoing maintenance cost. *Complexity:* M (1-2 wk to bootstrap).
- *If not implemented:* regressions ship silently (already have contract drift as evidence). *Validation:* CI green gate; coverage of pure logic > 80 %.
- *Benefit:* enables rapid safe iteration.

**R15 — Structured logging, request IDs, credential-free logs, retention [S]**

- *Problem:* plain text, 5 MB×5 retention (25 MB — hours at production volume), no request correlation, credentials currently logged (R2). *Where:* `core/logging.py`.
- *Recommendation:* JSON lines with `request_id` middleware, per-route timing, redaction filter, ship to file → Loki/ELK later; retention sized by compliance.
- *Complexity:* S (2-3 d). *If not implemented:* no forensic trail, impossible to correlate an incident. *Validation:* log query by request_id returns full trace. *Benefit:* operational debuggability + audit input.

**R16 — Split liveness/readiness probes [S]**

- *Problem:* one `/health` does DB + MediaMTX (3 s) + Redis per request; conflates liveness with dependency health. *Where:* `health.py`.
- *Recommendation:* `/health/live` (process up, < 10 ms), `/health/ready` (DB write check, cheap, cached 5 s), deep component check behind auth for dashboard; wire Docker/K8s healthchecks and nginx upstream checks to the right one.
- *Complexity:* S (1-2 d). *If not implemented:* orchestrator restarts healthy-but-dependency-degraded instances (or misses real failures). *Validation:* kill Redis → readiness still OK (fail-open documented) vs kill DB → readiness fails. *Benefit:* correct automated recovery.

**R17 — Global rate limiting, request limits, TLS, security headers [M]**

- *Problem:* only login is limited; no body-size caps; plain HTTP; no HSTS/CSP/frame headers; `/docs` exposed. *Where:* `auth.py:18`, `main.py`, `frontend/nginx.conf`.
- *Recommendation:* nginx `limit_req`/`limit_conn` per IP + app-level per-user write quota (reuse `incr_with_ttl`), `client_max_body_size`, TLS (use/replace `auto.crt`), security headers, disable `/docs` in production.
- *Complexity:* M (3-5 d). *If not implemented:* brute-force/DoS surface, plaintext credentials on the wire. *Validation:* load-gen shows 429s at configured thresholds; SSL labs-style header check. *Benefit:* baseline enterprise security posture.

**R18 — Fix frontend↔backend contract drift + status semantics [M]**

- *Problem:* ~15 dead endpoints (PTZ, `/sites`, `/stations`, `/cameras/{id}/stream`, `/cameras/onvif`, `PATCH /cameras/{id}/status|type|location`, `/dashboard/map`, `/devices/test-connection`); `CameraContext.refreshStatuses` polls `GET /cameras` and maps `s.active !== false` (field doesn't exist → always "online"); double camera polling (10 s + 30 s). *Where:* `frontend/src/api/*`, `CameraContext.jsx:38-59`.
- *Impact:* features silently broken, wrong online/offline in UI, wasted requests, misleading dashboards.
- *Recommendation:* inventory actual routes vs calls (contract test from R14), either implement or remove each dead call, poll `/cameras/statuses` (or SSE from R22) for status, single poll cadence, delete/flag `_legacy` pages and unused services (`orgService`, `ptzService`, `deviceService`) or schedule their backend features.
- *Complexity:* M (1-1.5 wk). *If not implemented:* UI keeps lying about camera state — unacceptable for a VMS. *Validation:* e2e smoke (login → add camera → see true status → live view) with zero 404/405 in network log. *Benefit:* trustworthy status + less load.

**R19 — Session management: refresh tokens, fail-closed revocation [S-M]**

- *Problem:* 12 h access token, no refresh; revocation/cutoff checks fail **open** on Redis errors (`cache.get_json` → None); revocation keys evictable at 128 MB `volatile-ttl`. *Where:* `config.py:34`, `cache.py:82-96`, `deps.py:73-82`, `docker-compose.yml:73-77`.
- *Recommendation:* short-lived access token (15-60 min) + refresh token rotation; security checks fail **closed** for revocation specifically (or keep a tiny dedicated Redis DB/instance for security keys with `noeviction`); bump memory; document outage behavior.
- *Complexity:* S-M (3-5 d). *If not implemented:* stolen/revoked tokens stay valid during Redis blips; 12 h irrevocable window. *Validation:* revoke → immediately rejected even with Redis stopped. *Benefit:* real session control.

**R20 — Audit logging for surveillance actions [M]**

- *Problem:* no record of who viewed/exported/changed what. *Where:* absent entirely (no table).
- *Recommendation:* append-only `audit_log` (actor, action, camera, ip, ts) written for: login, stream view token issuance, playback start, clip export, camera/NVR/user mutations, rights changes; partitioned; admin-queryable; tamper-evident (hash chain optional).
- *Complexity:* M (4-6 d). *If not implemented:* no forensics/compliance (most enterprise surveillance audits require it). *Validation:* every mutating route has a test asserting an audit row. *Benefit:* compliance + incident investigation.

### P2 — Performance & scalability improvements

**R21 — Precomputed dashboard aggregates [S-M]**

- *Problem:* dashboard recomputes O(fleet) on miss (`dashboard.py:55-159`). *Why:* aggregates derived at read time. *Where:* `dashboard.py`.
- *Recommendation:* background monitor maintains `vms:agg:*` counters (total/online/offline/live) refreshed on status change + 5 s; endpoints read them.
- *Complexity:* S-M (3-4 d, depends on R7). *If not done:* dashboard stays the slowest page. *Validation:* dashboard p95 < 50 ms at 10 k cameras (simulated). *Benefit:* O(1) dashboards.

**R22 — Status storage as hash + SSE push (replace polling) [M]**

- *Problem:* N Redis keys per fleet, client polls every 10-30 s; nginx `/ws/` unused. *Where:* `cache.py`, `status.py`, `CameraContext.jsx`.
- *Recommendation:* one `HMSET` per sweep; `SSE /api/v1/stream/status` fed by Redis pub/sub; fallback polling for old clients.
- *Complexity:* M (1 wk). *If not done:* request volume scales with viewers, not with changes. *Validation:* 100 tabs, < 1 req/s on API, updates < 2 s after change. *Benefit:* real-time UI with ~zero read load.

**R23 — Async SQLAlchemy + asyncpg + PgBouncer [M]**

- (See R11; tracked separately for the driver/pool piece.) *Complexity:* M (4-6 d incl. R5 follow-through).

**R24 — Indexing, partitioning, retention for event volumes [M]**

- *Problem:* no indexes beyond PK/unique; no event tables yet. *Where:* models + migrations.
- *Recommendation:* §11 plan; implement together with health/audit tables (R7/R20). *Complexity:* M (4-6 d). *If not done:* first event feature becomes the outage. *Validation:* EXPLAIN plans on health queries stay index-bound at 10 M rows (seeded). *Benefit:* millions of records without degradation.

**R25 — Redis capacity & key-policy hardening [S]**

- *Problem:* 128 MB `volatile-ttl`, security keys evictable, `max_connections=64` noted as exhausted during startup. *Where:* `docker-compose.yml:60-84`, `redis.py:73-82`.
- *Recommendation:* 1-2 GB (per tier table), separate DB/instance for security keys with `noeviction`, monitor `evicted_keys`.
- *Complexity:* S (1 d). *If not done:* silent auth bypass via eviction under memory pressure. *Validation:* `INFO stats` shows zero evictions under load. *Benefit:* cache correctness.

**R26 — Event-driven layer: Redis Streams now, broker on trigger [M]** (see §12 decision matrix)

- *Problem:* no event backbone for status/alerts/future recording events. *Recommendation:* Streams + consumer groups inside the monolith; formal NATS/Kafka evaluation gate at recording/AI launch or 5 k cameras.
- *Complexity:* M (1 wk). *If not done:* ad-hoc callbacks become unmaintainable as features land. *Validation:* consumer-restart-without-loss test (Streams XAUTOCLAIM). *Benefit:* durable events without broker ops cost.

**R27 — Media plane scaling & recording integration [L]**

- *Problem:* single MediaMTX, no benchmark, `record: false`, no stream failover. *Where:* `mediamtx.yml`, compose, `services/mediamtx.py`.
- *Recommendation:* benchmark (R30) → shard by path hash with dual-registration failover; internal-only API (R3); recording strategy per §13; keep `sourceOnDemand`.
- *Complexity:* L (2-3 wk incl. tests). *If not done:* viewing capacity unknown and unproven. *Validation:* sustained concurrent-viewer tests per tier table; kill one MediaMTX → affected shards recover ≤ 30 s. *Benefit:* proven, resilient video plane.

**R28 — Observability stack [M]**

- *Problem:* no metrics, no tracing, tiny logs.
- *Recommendation:* Prometheus + Grafana + Alertmanager; `prometheus-fastapi-instrumentator` (latency/error histograms), `node_exporter`, `postgres_exporter`, `redis_exporter`, scrape MediaMTX `:9998`; custom gauges: `camera_online`, `probe_duration`, `stream_publishing`, `job_queue_depth`; dashboards per §15 SLOs; alerts on SLO burn.
- *Complexity:* M (1 wk). *If not done:* you cannot prove capacity claims or detect degradation. *Validation:* every SLO in §15 has a dashboard panel + alert. *Benefit:* measurable performance, capacity data for R30.

**R29 — Resilience patterns: timeouts/retries/circuit breakers/graceful shutdown [M]**

- *Problem:* MediaMTX client fixed 5 s, no retries; ONVIF threads overrun cancellations; no backoff/jitter anywhere; no circuit breaker for dead subnets. *Where:* `mediamtx.py:50`, `onvif.py`, `status.py`.
- *Recommendation:* httpx transport retries (idempotent GETs only) with jittered backoff; per-subnet/`/24` circuit breaker for probes; global timeouts budget; SIGTERM drain + release locks + reconcile paths on boot (R8); degradation matrix (Redis down → serve stale status with `X-Stale: true`).
- *Complexity:* M (1 wk). *If not done:* one dead network segment still drags probes. *Validation:* chaos test: kill Redis/MediaMTX/DB individually → API stays within SLO or fails fast correctly. *Benefit:* fault isolation as required by the brief.

**R30 — Load & capacity testing program [L, continuous]**

- *Problem:* zero evidence for any capacity number.
- *Recommendation:* matrix 100/250/500/1 k/5 k/10 k using `start-fake-cameras.ps1` (extend to N), k6/locust for API, WHEP smoke for streams; test types: **load** (sustained 1 h at target), **stress** (2× target), **spike** (0→target in 60 s), **endurance** (8-24 h for leaks/memory growth), **failure-recovery** (kill Redis/DB/MediaMTX/10 % cameras mid-run); record every number in a capacity report; every P2 change must show before/after metrics (R28).
- *Complexity:* L (1-2 wk setup + continuous). *If not done:* all capacity claims remain unsupported (explicitly prohibited by the brief). *Validation:* report exists with reproducible scripts. *Benefit:* defensible sizing for procurement.

**R31 — Deployment hardening: compose limits, healthchecks, multi-worker, CI/CD, backups [M]**

- *Problem:* no resource limits, no backend healthcheck (`depends_on: service_started` only), single worker, no backup automation, no CD. *Where:* `docker-compose.yml`, `Dockerfile:26`.
- *Recommendation:* `--workers N` (with Redis present — already designed for it), mem/cpu limits, healthchecks wired to R16, rolling restart procedure (drain → deregister → start), automated pg_dump + restic offsite, GH Actions build/test/publish, env promotion (dev/staging/prod).
- *Complexity:* M (1 wk). *If not done:* manual, error-prone ops. *Validation:* fresh-host deploy from docs in < 30 min; restore drill succeeds. *Benefit:* repeatable, recoverable operations.

### P3 — Future enhancements (with trigger conditions)

**R31a — Recording & playback platform [XL, trigger: product requires VMS-side recording]**

- §13 design: segment indexing, retention policies, integrity checks, export pipeline, storage tiering; isolate on media/storage hosts. *Benefit:* true VMS capability instead of NVR dependency.

**R31b — Broker + AI/analytics event pipeline [L, trigger: ANPR/face/line-crossing backend is actually built]**

- Currently frontend-only pages; when built: NATS JetStream (or Kafka at 10 k), DLQ, idempotent consumers, GPU inference service separate from API tier, event → alert → notification fan-out. *Benefit:* scalable analytics without touching the API tier.

**R31c — Multi-site / HA / Kubernetes [XL, trigger: second site or 99.9 % SLO contract]**

- K8s only then; Postgres Patroni/managed, Redis Sentinel, MediaMTX geo-shard, DR runbooks, RPO/RTO drills. *Benefit:* survives site loss.

**R31d — Multi-tenancy (org/site) re-decision [M, trigger: product decision]**

- Org columns were dropped (`f6a7b8c9d0e1`) but frontend still calls `/sites`,`/stations`; either re-add tenancy models with row-level security or remove the dead frontend surface (fold into R18). *Benefit:* ends a half-implemented feature state.

**R31e — OpenTelemetry tracing [M, trigger: after metrics exist (R28)]**

- Trace a request across API → Redis → MediaMTX → job runner. *Benefit:* deep latency forensics.

---

## 19. Expected Benefits (summary by priority)

| Priority | Aggregate benefit |
|---|---|
| **P0** | System becomes *safe to expose*: no anonymous control, no credential leaks, correct storage engine — prerequisite for any production use. |
| **P1** | System becomes *operable and predictable*: stable API latency independent of fleet size, fast restarts, bounded background work, trustworthy status, tested changes. |
| **P2** | System becomes *measurable and scalable*: O(1) dashboards, push updates, proven media capacity, resilience to single-component loss, evidence-based sizing. |
| **P3** | System becomes *a full enterprise VMS*: recording, analytics, multi-site HA — added only when triggered, on top of a hardened base. |

---

## 20. Final Production-Readiness Assessment

**Current state: NOT production-ready — score ~3/10 against the enterprise brief.**

| Dimension | Score | Note |
|---|---|---|
| Functional core (camera/NVR management, live view) | 7/10 | Solid for ≤100 cameras; contract drift erodes it |
| Security | **1/10** | Unauthenticated APIs + credential disclosure + open MediaMTX |
| Performance at 1,000 cameras | 3/10 | Request-driven O(fleet) probing, blocking loops, single worker |
| Reliability/HA | 2/10 | No jobs, no failover, blocking startup, fail-open auth checks |
| Observability | 1/10 | Text logs only |
| Data layer | 2/10 | SQLite, no event/audit schema, no retention |
| Engineering process | 2/10 | No tests, no CI, unpinned deps |
| Streaming design (on-demand, WHEP-direct) | 8/10 | The right architecture — needs auth + benchmarking |

**Verdict:** the codebase is an excellent **foundation** with a correct high-level streaming design and unusually thoughtful caching code, but it carries deliberate LAN-lab assumptions (documented in `PROMPT.md`, `mediamtx.yml`, `models/camera.py`) that are disqualifying in production. **Path to readiness:** execute P0 (3-5 weeks) → P1 (6-10 weeks) → validate with the R30 test program → proceed to P2 as scale demands. Estimate **~4-6 months** of focused work to a defensible "1,000 cameras, production-grade" state, with P3 items (recording platform, analytics, multi-site) scoped separately.

**Nothing has been implemented.** Approval of this roadmap (or a subset — suggested first sprint: **R1, R2, R3, R4**) is required before any code or configuration changes are made.
