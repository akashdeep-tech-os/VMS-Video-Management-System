# Critical Performance Bottlenecks — VMS Backend

> Extracted from `ARCHITECTURE-REVIEW.md` (§4). Ranked by real-world impact at 1,000+ cameras.
> These are the **only** ones worth losing sleep over; everything else in the full report is secondary.
>
> **Status: analysis only — no code or configuration changes have been made.**

---

## 🔴 1. Status probing happens ON the request path (worst bottleneck)

- **Where:** `services/status.py` → called by `/cameras/statuses`, `/dashboard/stats`, `/dashboard/summary`, `/dashboard/camera-stats`
- **Problem:** Every dashboard/status request triggers a **TCP probe to every camera** (semaphore 20, 2 s timeout) and `asyncio.gather`s all results *inside the request*.
- **Why it hurts:** At 1,000 cameras with a cold/flushed cache: 1,000 probes ÷ 20 concurrent × up to 2 s = **up to ~100 s for one API call**. All Redis keys expire at the same moment (15 s TTL) → **probe storm every 15 s** against the camera network.
- **Bottom line:** Dashboard latency is physically tied to camera-network RTT. No amount of caching at the API layer fixes the root cause.
- **Fix direction:** Background health monitor (staggered/jittered probes) writing to Redis/Postgres; API reads precomputed state only.

---

## 🔴 2. Startup re-registration blocks the entire service

- **Where:** `main.py:24-79` (`_reregister_all_cameras` inside `lifespan`)
- **Problem:** Sequential loop: **3 MediaMTX HTTP calls + 1 DB commit per camera**, all before the app accepts a single request.
- **Why it hurts:** 1,000 cameras = **~3,000 sequential HTTP calls** before startup completes. Slow MediaMTX (5 s timeout) → tens of minutes of downtime on *every* restart/deploy.
- **Bottom line:** Every backend restart is a fleet-wide outage window.
- **Fix direction:** Serve traffic immediately; run the sweep as a bounded-concurrency job (e.g., 16 in flight), reconciling diffs instead of replace-all.

---

## 🔴 3. Unbounded sequential MediaMTX loops inside single HTTP requests

- **Where:** `nvr.py:460-477` (`delete_nvr`) and `nvr.py:174-242` (`_sync_channels`)
- **Problem:**
  - `DELETE /nvrs/{id}` = **3 HTTP calls per camera, sequentially** (3,000 calls at 1,000 channels) — inside one request, with the DB transaction held open across all the `await`s.
  - NVR discovery = 3 calls per channel (up to 128 channels/request = 384 calls).
- **Why it hurts:** Guaranteed gateway timeout (nginx `proxy_read_timeout 300 s`) → half-deleted state, locked DB rows, hung workers.
- **Bottom line:** Any NVR operation at scale will time out and corrupt in-flight state.
- **Fix direction:** Return `202 {job_id}` and move the MediaMTX calls to a background job runner with bounded concurrency and short transactions.

---

## 🔴 4. Unqueued, unbounded ffmpeg clip exports

- **Where:** `playback.py:332-394`
- **Problem:** `subprocess.run(timeout=duration + 120)` in a shared thread, **no queue, no concurrency cap, no size limit**. Export window can be up to 24 h — and RTSP playback is *real-time*, so a 24 h export occupies a thread for ~24 hours.
- **Why it hurts:** A few concurrent exports **exhaust the default thread pool** → status probes, logins (PBKDF2), and everything else starve at the same time. Trivial to trigger accidentally or maliciously.
- **Bottom line:** One user clicking "export full day" on two cameras can degrade the whole API.
- **Fix direction:** Job queue with concurrency 1-2, hard duration/size caps, temp-dir quota, progress endpoint, orphan cleanup.

---

## 🟠 5. Blocking synchronous DB calls on the event loop

- **Where:** `core/database.py` + every route (`get_db` yields a sync `Session` used inside `async` handlers)
- **Problem:** ORM loads and commits run **directly on the event loop**. SQLite takes a single-writer lock (no `busy_timeout` configured) → `database is locked` errors under any concurrent write.
- **Why it hurts:** Any DB hiccup freezes *all* concurrent requests, not just the one doing the query. Gets much worse the moment PostgreSQL + more workers are introduced without switching to async.
- **Bottom line:** Single event loop = single point of latency for the whole API tier.
- **Fix direction:** SQLAlchemy async engine + `asyncpg` (paired with the SQLite → PostgreSQL migration), pool sizing, statement timeouts.

---

## 🟠 6. O(fleet) read payloads with no pagination + one global cache key

- **Where:** `cameras.py:87-97` (`GET /cameras`)
- **Problem:** Returns the **entire fleet** (including plaintext passwords) with no `limit`/`cursor`, cached under a **single global key** (`vms:cache:cameras:list`) that any mutation anywhere invalidates.
- **Why it hurts:** At 10,000 cameras → multi-MB responses every poll; one camera edit = cache stampede as every worker re-reads and re-serializes the full fleet.
- **Bottom line:** Response size and cache invalidation cost both grow linearly with fleet size.
- **Fix direction:** Cursor pagination (cap ≤ 500 rows), filters, per-page cache keys or no list cache, ETag support.

---

## 🟠 7. Polling amplification from the frontend

- **Where:** `frontend/src/context/CameraContext.jsx:50-59`, `Dashboard.jsx:143`
- **Problem:** `GET /cameras` polled on **two timers (10 s + 30 s, both calling `list()`)**, `/system/health` every 5 s, `/cameras/statuses` from Reports — and the status poll doesn't even hit the status endpoint (it derives "online" from a field that doesn't exist, so it's wrong *and* wasteful). nginx already has an unused `/ws/` location — there is **no push channel**.
- **Why it hurts:** Request volume scales with *number of open tabs*, not with actual state changes.
- **Bottom line:** Every viewer multiplies backend load for data that rarely changes.
- **Fix direction:** SSE/WebSocket push for status changes (via Redis pub/sub), single poll cadence as fallback.

---

## 🟡 8. Shared default thread pool (contention by design)

- **Where:** `auth.py:36` (PBKDF2, 390k iterations ≈ 100-200 ms each), `status.py:36` (TCP probes), `onvif.py:201-218` (ONVIF probes — threads **keep running after `wait_for` cancels**, zombie threads up to 12-26 s), `playback.py:379` (ffmpeg)
- **Problem:** All of these share **one default executor** (`min(32, cpu+4)` threads).
- **Why it hurts:** A burst of logins + a probe sweep + one export = pool exhaustion → everything queues behind everything else.
- **Bottom line:** No isolation between unrelated workloads.
- **Fix direction:** Dedicated executors per workload class (probes / crypto / ffmpeg), fix ONVIF thread cancellation, circuit breakers for dead subnets.

---

## The short list (if you fix only 4 things)

| # | Bottleneck | One-line fix |
|---|---|---|
| 1 | Probing on the request path | Background health monitor; API reads precomputed state |
| 2 | Blocking startup sweep | Move re-registration to a bounded async job |
| 3 | Inline bulk MediaMTX loops | Return `202` + job queue |
| 4 | Unqueued ffmpeg exports | Queue with concurrency cap + duration limit |

Fix these four and the backend's latency profile stops depending on fleet size. Everything else in the full report (Postgres, pagination, SSE, metrics) builds on top of them.

---

### Mapping to the full roadmap

| Bottleneck | Recommendation ID(s) in `ARCHITECTURE-REVIEW.md` |
|---|---|
| 1 — Request-path probing | R7 (background monitor), R21 (precomputed aggregates) |
| 2 — Startup sweep | R8 (async re-registration) |
| 3 — Inline bulk loops | R10 (job system) |
| 4 — ffmpeg exports | R9 (bounded export queue) |
| 5 — Sync DB on event loop | R11 / R23 (async SQLAlchemy + asyncpg) |
| 6 — No pagination | R12 (pagination + cache granularity) |
| 7 — Frontend polling | R18 (contract fix), R22 (SSE push) |
| 8 — Shared thread pool | R29 (resilience patterns, dedicated executors) |
