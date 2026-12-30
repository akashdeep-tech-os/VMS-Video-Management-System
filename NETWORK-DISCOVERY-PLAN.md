# Enterprise Auto Network Discovery implementation plan

See the [pilot implementation and deployment guide](NETWORK-DISCOVERY.md) for the delivered behavior, API, validation, and remaining release gates.

## 1. Scope and release gates

This plan targets the FastAPI and React application in this checkout. The first release can inventory reachable video devices within one explicitly configured deployment boundary, using a discovery worker with access to that network. Phase 1 covers source review, design, and baseline validation. Production enrollment depends on the following architecture decisions and acceptance criteria.

| Gate | Evidence from this checkout | Required outcome |
|---|---|---|
| Device credential protection | `Camera` and `NVR` store device passwords in ordinary columns. `CameraRead` and `NVRRead` inherit password inputs. The camera and NVR routers lack application-level authentication dependencies. The NVR credential update client sends `plainPassword` as a query parameter. | Use credential-free response models and protect management operations at the API boundary. Move credential updates into request bodies and sanitize logs, cached objects, validation errors, and MediaMTX errors. Establish the approved at-rest device credential store or encrypted storage provider and preserve reads of existing credentials during a separately reviewed rollout. Verify live, playback, reconciliation, and manual Add Device callers against the hardened contract. |
| Tenant and site authority | `User` has global roles and per-camera channel rights. `Camera` and `NVR` lack tenant or site ownership. Alembic revision `f6a7b8c9d0e1` removed camera site placement. Recorder endpoint uniqueness is global. | For multi-site enrollment with overlapping IPs, integrate an authoritative site membership and placement model and a site-specific route for both verification and MediaMTX. A configured network label alone provides only a scan boundary. Until persistent site ownership and routing exist, production eligibility is limited to a single routed inventory boundary with unambiguous targets. |
| Verified recorder channels | `/nvrs/discover-cameras` preview reports zero channels. The write path generates consecutive channel rows and RTSP paths from a count and brand hint. `/nvrs/{id}/channels` lists rows already in the database. | Implement a read-only ONVIF or documented vendor channel adapter. A profile can represent an alternate stream on the same channel. An ONVIF video source is mapped to a recorder channel only when the integration establishes a stable mapping. Expose channel selection and enrollment for validated mappings, with an explicit unsupported state elsewhere. |
| Safe device-facing transport | The installed `onvif-zeep` camera constructor follows device-advertised service addresses and attempts an event subscription. The current helper sends RTSP `OPTIONS` and tests for `200 OK`. | Build the discovery transport around pinned, approved destinations and explicit read-only ONVIF operations. Establish RTSP stream availability with an appropriate protocol-level check on an approved direct or recorder-relayed endpoint. Keep legacy probe behavior outside discovery. |
| Deployment and regression boundary | Docker Compose runs the backend on a bridge. The repository uses SQLAlchemy and Alembic with SQLite defaults. Requirements omit MySQL and PostgreSQL drivers. The tree includes recorder playback and export but provides no persistent VMS recording, licensing service, or backend AI/ANPR integration to exercise. | Validate LAN multicast from the worker's actual network namespace. Test migrations and registration against isolated instances of each supported database with its deployment driver. Validate integration with external recording, licensing, AI or ANPR systems where the target deployment supplies them. |

## 2. Existing application and reuse

| Area | Current path | Reuse in discovery |
|---|---|---|
| Device Management | `frontend/src/pages/settings/AddCamera.jsx` owns device data and the manual modal. `CameraHeader.jsx` routes both header buttons to `onAddClick`. | Add `onDiscoveryClick` and a dedicated dialog. Refresh the Device Management camera and recorder lists and Live View after a successful import. |
| Manual enrollment | `AddCameraModal.jsx` uses `POST /cameras`, `POST /cameras/rtsp`, and `POST /nvrs/discover-cameras` through the domain clients. `apiClient.js` adds bearer authentication and understands FastAPI errors. | Use the existing API client and UI tokens. Extract only the necessary write-path logic to a tested shared service after the credential and access gates. Preserve manual defaults and error behavior through regression tests. |
| Camera registration | `backend/app/api/routes/cameras.py` checks the standalone IP and port tuple and calls MediaMTX registration and cache invalidation. `create_camera` currently persists a row without live ONVIF verification. | Pass previously verified metadata and stream descriptors into the shared registration service. Keep the MediaMTX path naming, main/sub/mobile behavior, stream status, and cache invalidation contract. |
| Recorder registration | `backend/app/api/routes/nvr.py` contains recorder naming, linked-channel lookup, legacy channel adoption, template conventions, and channel-to-MediaMTX registration. The camera model has a unique `(nvr_id, channel)` index. | Reuse naming and adoption where ownership is unambiguous. Add a path that enrolls explicit validated channel descriptors and preserves recorder-side RTSP routing for internal PoE channels. Keep manual enrollment behavior covered independently. |
| ONVIF and RTSP | `backend/app/services/onvif.py` has RTSP URL construction, camera metadata and Media1 probing, plus main/sub/mobile path helpers. `playback_urls.py` implements recorder playback URL conventions. | Share reusable value formatting. Bind discovery clients to guarded service addresses with local WSDLs and use explicit Media1 and Media2 workflows. Keep playback conventions in the existing service. |
| Background services | `backend/app/main.py` starts MediaMTX reconciliation and camera health monitoring in the FastAPI lifespan. `core/redis.py` and `core/cache.py` implement optional, fail-open caching and coordination. | Follow the lifespan cleanup pattern and use the Redis connection infrastructure where suitable. Discovery needs fail-closed cross-worker job admission and cancellation coordination. The existing fail-open lock has a different availability contract. |
| Auth, audit, database | `core/deps.py` supplies `require_admin`. `core/rbac.py` implements `ADMIN` and `USER`. `core/logging.py` configures rotating logs. `core/database.py` provides the SQLAlchemy engine and session factory. | Require admin plus server-side scan scope authorization. Emit structured, credential-free audit events to the deployment log sink. Use portable SQLAlchemy queries and short-lived worker sessions. |
| Status delivery | No application WebSocket or SSE path for job status was found. MediaMTX WHEP delivers WebRTC video on a separate path. | Poll discovery job metadata and result revisions using the existing client. |

## 3. Proposed architecture

```mermaid
flowchart LR
    UI[Device Management dialog] --> API[Authenticated discovery API]
    API --> POLICY[Scan scope and rate policy]
    POLICY --> JOBS[Bounded job coordinator]
    JOBS --> STATE[Ephemeral job state and paged results]
    JOBS --> WORKER[Authorized discovery worker]
    WORKER --> ADAPTERS[ONVIF, neighbor cache, ICMP, targeted TCP]
    ADAPTERS --> VERIFY[Guarded ONVIF and RTSP verification]
    VERIFY --> CHANNELS[Read-only recorder channel adapter]
    VERIFY --> STATE
    CHANNELS --> STATE
    API --> ENROLL[Shared device enrollment service]
    STATE --> ENROLL
    ENROLL --> DATABASE[(Existing SQLAlchemy registry)]
    ENROLL --> MEDIA[MediaMTX path management]
    API --> AUDIT[Structured audit events]
    ENROLL --> AUDIT
```

- **Authorization and target policy.** Define server-managed scan scopes with an opaque ID, worker identity, interface/source address, allowed IPv4 networks and allowed protocol/port combinations. The selected range must fit entirely within the operator's assigned scope and the configured host budget. Validate before host expansion. Treat user scope selection as a narrowing constraint. Deny loopback, link-local, management and infrastructure destinations, including local service IPs, before any probe. Verify the effective source/interface and skip profiles whose interface is down or missing. Use the approved route table for routed subnets and VPNs. Scope job and result reads to the owner and authorized scan scope.
- **Safe protocol clients.** Correlate bounded ProbeMatch datagrams with the sent probe, validate response sender and namespace, cap message, scope, and endpoint counts, and disallow external XML resources. Treat `XAddrs`, subsequent ONVIF service addresses, stream URIs and redirects as device input. Permit only configured protocols and ports on the approved literal device address, disallow userinfo on accepted endpoints, and turn off automatic redirects and proxy inheritance. Use a pinned or trusted certificate policy for HTTPS. Apply the same destination policy before passing a source to MediaMTX and enforce egress rules for the worker and media plane. Feed verified IDs into the API instead of accepting an arbitrary verification URL. [ONVIF Core Specification](https://www.onvif.org/specs/core/ONVIF-Core-Specification.pdf) · [OWASP SSRF Prevention](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)
- **Discovery evidence.** Send ONVIF WS-Discovery probes on the selected approved local interface and parse endpoint references, types, scopes, and device service addresses. Support the standard device type and legacy video transmitter type. Read cached Linux neighbors and Windows neighbors by interface, with an unavailable-capability state when privileges or tooling are absent. Named modes comprise ONVIF-only and hybrid, with optional throttled ICMP and a bounded set of configured TCP probes. A failed ICMP response has no effect on other evidence. An open port or neighbor entry establishes reachability evidence. Only suitable ONVIF or vendor evidence establishes a supported device type. [ONVIF discovery type requirements](https://www.onvif.org/wp-content/uploads/2026/01/ONVIF_Device_Feature_Discovery_Specification_25.06.pdf#page=51)
- **Verification and classification.** Read device identity and capabilities after an explicitly requested credential attempt, then enumerate bounded Media1 or Media2 profiles and retrieve stream URIs. Keep device type, availability, verification, authentication, and registration as independent fields. Use Unknown when evidence cannot distinguish a camera, encoder, NVR, or DVR. A verification receipt binds an expiring result revision and selected profiles to the operator, scan scope, and authorized destination. Classify valid credentials without a usable stream separately from readiness to add. Treat offline or unavailable channels as such when the source API establishes that state. [ONVIF Network Interface Specifications](https://www.onvif.org/profiles/specifications/)
- **Jobs and resource limits.** Use bounded queues, a dedicated discovery network budget, separate DB work from network waits, and configurable per-operation and job deadlines. Progress describes the current stage and completed work. Keep partial results after cancellation and timeout. Close sockets, cancel subprocesses, and release leases on shutdown. Permit limited retries for transient unauthenticated network probes inside the deadline. Make explicit credential verification one operator-initiated attempt per target subject to a per-user and per-target rate limit. Avoid resuming credential operations after restart. Mark previously running jobs interrupted if their worker lease expires.
- **State and multi-worker coordination.** For a declared single-worker development run, use a bounded expiring in-memory store. For shared deployments, keep jobs, results, cancellation, and rate admission in Redis with atomic admission, lease renewal, and owner-bound transitions. Discovery is unavailable when required coordination is unavailable. The existing cache is configured for eviction. A deployment needs a budget and eviction policy that protect discovery coordination, or a separately provisioned Redis endpoint through the same client library. Exercise the missing-lease path before rollout. Keep credentials out of Redis, job results, and browser persistence.
- **Site worker boundary.** Define a local executor interface behind the coordinator. The same interface can support a future authenticated site worker with site-bound job assignments, outbound authenticated transport, and worker-side scope enforcement. The server can probe routed authorized ranges from the available route, while LAN multicast and neighbor discovery depend on the selected worker's network namespace and Layer 2 adjacency. Access to a PoE-internal address is never required to enumerate recorder-hosted streams. Validate playback and live routing independently of discovery success. [Docker bridge networking](https://docs.docker.com/engine/network/drivers/bridge/) · [Docker host networking](https://docs.docker.com/engine/network/drivers/host/)

## 4. Proposed API under `/api/v1/discovery`

All routes require an active administrator and server-side scope checks. Use FastAPI JSON response models with `snake_case` fields and safe error codes and messages. Submitted credentials use secret-valued request fields with validation errors stripped of input values. Verification and import network work run as bounded background operations.

| Method and path | Contract |
|---|---|
| `GET /interfaces` | Return authorized scopes, usable interfaces, attached or routed CIDRs, and available methods and modes. Include a machine-readable reason when a configured scope is unusable. |
| `POST /jobs` | Accept `{scope_id, range, mode}` with an optional stored interface selector where a scope allows more than one. Return `202` with job ID and queued state. The server resolves ranges, ports, and worker from policy. |
| `GET /jobs/{id}` | Return status, current stage, progress counts, elapsed time, result revision, summary counts, and safe warnings. States are queued, running, completed, cancelled, failed, timed out, and interrupted. |
| `GET /jobs/{id}/results` | Return paged results, total match count, and revision; accept bounded page size, search, and type, verification, or registration filters. Keep result IDs and order stable across incremental updates. |
| `POST /jobs/{id}/cancel` | Idempotently request cancellation and return the current job state. A cancelled job retains available results until expiry. |
| `POST /devices/verify` | Accept `{job_id, devices, common_credentials}` with result IDs and optional per-device credential overrides. Return `202` with an operation ID. Store only sanitized verification evidence and a short-lived credential-bound receipt. |
| `POST /devices/channels` | Start read-only channel enumeration for a verified recorder. Accept its result ID, verification receipt, and credentials when required. Return `202` with an operation ID. Results contain verified channel identities, labels, known availability and credential-free stream information. |
| `POST /devices/import` | Accept a bounded list of verified result IDs, their receipts and permitted profile/channel IDs, display names, and fresh credentials. Return `202` with an operation ID. Validate an idempotency key before work is queued. |
| `GET /operations/{id}` | Return operation status and safe per-device or per-channel outcomes. Include created registry IDs and distinguish rejected, duplicate, failed, and stream registration pending cases. |

Use `403` for a visible scope action the current role cannot perform, `404` for absent or out-of-scope job/result IDs, `410` for a recognized expired job, `422` for invalid ranges or selections, `409` for overlapping active work or stale verification, `429` for admission limits, and `503` when the worker or required coordination is unavailable. Frontend status polling starts around 1.5 seconds while running, refreshes the visible results when the revision changes, backs off on transient failures, and stops for terminal jobs or when the dialog closes.

## 5. Enrollment and duplicate handling

1. Deduplicate sightings within a scope using normalized ONVIF endpoint reference, verified manufacturer and serial, trusted unicast MAC where applicable, and approved endpoint and service identity. Keep identifiers with their evidence source. Preserve distinct verified identities behind one IP or any ambiguous matches for operator review.
2. Match registered rows using bounded batched queries through SQLAlchemy. Use the manufacturer/serial columns where present and reliable. Match old records using the complete normalized endpoint and treat missing serials, reused MACs, or conflicting evidence conservatively. Use `(nvr_id, channel)` for existing recorder camera rows.
3. Recheck duplicates in the enrollment transaction. Share the same identity guard with manual writes when a concurrency guarantee requires it. The existing application-level standalone endpoint check is subject to concurrent insert races. Durable site-scoped endpoint and identity uniqueness would require a reviewed, reversible Alembic migration with explicit ownership and backfill rules. Prefer the existing NVR and channel constraints for the single inventory case.
4. Require a valid verification receipt and current scope authorization per item. Pass the verified stream descriptor and identity metadata into shared registration. Use one transaction per top-level device and scoped savepoints or explicit channel outcomes where needed. Commit core registry data before external publication, then reconcile failed or interrupted MediaMTX work using the existing reconciliation path. A retry should report or reuse the prior registration, with incomplete stream setup shown separately.
5. Accept common and per-device credentials only for selected items. Keep request credentials in a bounded execution context for its lifetime, never in scan results or audit logs. Use the approved persistent credential layer only when enrollment commits. Redact credentials leaving the application through errors, logs, test fixtures, browseable device responses, or MediaMTX-facing diagnostics. Require the approved secure transport for credentialed requests across trust boundaries.

## 6. Frontend integration

Add a dedicated themed, keyboard-accessible dialog launched with `onDiscoveryClick` and a network icon. Reuse existing React and Tailwind theme variables and leave the manual entry flow on its original callback. Use a responsive configuration panel for interface/scope, detected ranges, custom range, mode, and scan controls. Show progress, elapsed time and distinct queued, loading, empty, blocked, partial, cancelled, timeout, and restart states using ordinary text and accessible status announcements.

Keep summary counts for total, IP cameras, recorders, already registered, new, and unknown or unverified. Use a paged table with stable selection, search and filters, page-relative row numbering from the server offset, and an explicit select-all scope. Include checkbox, row number, IP, MAC, manufacturer, model, type, ONVIF endpoint/port, RTSP port, method, availability, authentication, registration, and actions. Horizontal scrolling on narrow screens keeps full table details available. Use Unknown or Not Available for missing evidence.

The verification action opens common credentials and individual overrides, then shows available stream profiles or the supported recorder's channel list with individual and select-all actions. The import action summarizes individual outcomes and clears submitted secrets from component state. Refresh Device Management and Live View after committed changes, including a partially successful batch. Scroll, focus restoration, theme, and mobile touch behavior are part of acceptance.

## 7. Implementation order and sign-off

| Phase | Deliverable | Exit criteria |
|---|---|---|
| 1. Assessment | This plan and checkout evidence | Identify reusable paths and critical blockers before application changes. |
| 2. Discovery worker | Approved interface inventory, range policy, ONVIF and complementary adapters, result accumulator, and cancellable job lifecycle | Synthetic transport tests prove scope enforcement, bounded concurrency, correct evidence, and resource cleanup. The worker needs no enrollment access. |
| 3. API and UI | Admin-scoped job APIs, independent discovery dialog, polling and selection | Authorization and cross-scope negative tests, loading and error state tests, and successful build. Manual Add Device opens and submits through its original workflow. |
| 4. Verification and registration | Guarded Media1/Media2 verification, supported recorder channel adapters, shared registration, and per-item import outcomes | Close credential and ownership gates for the target deployment. Prove channel preview has no writes, concurrent import is idempotent, and the unchanged manual workflow and reconciler are functional. |
| 5. Security and performance | Regression, engine parity, load, and authorized lab tests | Produce the verification matrix below and record any blocked scenarios. Enable production rollout only for tested topologies and integration paths. |
| 6. Documentation and rollout | API and configuration reference, supported device matrix, deployment topology, validation results, rollback | Deploy with discovery and scheduled scans disabled. Enable for one lab or pilot scope before expanding. |

Planned additions are `backend/app/services/discovery/`, `backend/app/api/routes/discovery.py`, `backend/app/schemas/discovery.py`, `backend/tests/test_discovery_*.py`, `frontend/src/api/discoveryService.js`, and `frontend/src/components/cameras/NetworkDiscoveryModal.jsx` with UI tests. Expected integration points are `backend/app/main.py`, `backend/app/core/config.py`, the Redis connector if required for coordination, `CameraHeader.jsx`, and `AddCamera.jsx`. Enrollment can require narrowly scoped changes to camera and recorder routes and schemas after the release gates are resolved. A migration belongs in a separate reviewed rollout if the selected ownership or identity design needs one.

## 8. Configuration and deployment design

Proposed configuration is disabled by default and contains no credentials. Names and values are initial defaults to benchmark, with stronger deployment limits allowed.

| Setting | Proposed default or purpose |
|---|---|
| `DISCOVERY_ENABLED` | `false` |
| `DISCOVERY_SCOPES` | Empty, deployment-managed allowlist of worker/interface IDs, source addresses, exact authorized CIDRs, routes and service ports |
| `DISCOVERY_MAX_HOSTS` | 256 addresses per job |
| `DISCOVERY_MAX_ACTIVE_JOBS` | 1 per worker, with per-scope and global admission |
| `DISCOVERY_PROBE_CONCURRENCY` | 8 concurrent network operations, with rate pacing and separate smaller credential-operation capacity |
| `DISCOVERY_JOB_TIMEOUT_SECONDS` | 120, with a shorter connection timeout and a capped WS-Discovery window |
| `DISCOVERY_RESULT_TTL_SECONDS` | 900 for terminal jobs, with bounded history and a shorter verification receipt lifetime |
| `DISCOVERY_SCHEDULE_ENABLED` | `false`; when enabled, schedule authorized inventory jobs only through the same admission path |

Use a host with access to the selected surveillance segment or a dedicated worker network attachment. Container bridge interfaces report the container's network view. Validate multicast and neighbor discovery explicitly before declaring a Docker deployment capable. Keep existing operational database and streaming configuration in place. No database migration is required for temporary discovery state.

## 9. Verification and performance plan

| Suite | Required checks |
|---|---|
| Unit | Interface normalization, Linux/Windows neighbor parser fixtures, CIDR/range edge cases and limits, SOAP namespaces and correlation, malformed and oversized responses, device classification, deduplication conflicts, credentials and URI redaction, RTSP response handling, and evidence-derived state transitions. |
| Job and API integration | Authorization and site isolation, per-user and per-target rate limits, concurrent admission, shared coordination loss, cancellation with partial results, cleanup, restart and lease expiry, unsupported devices, paging and filtering, and validation of destinations at every transport boundary. |
| Enrollment and storage | Mock Media1 and Media2, vendor channels and recorder-internal cameras, correct password and invalid password, already-enrolled records, single and partial bulk success, race and retry, interrupted path publication, and old records with incomplete identity. Run against isolated SQLite, MySQL, and PostgreSQL environments with the applicable drivers and schema. |
| Frontend and application regression | Separate header buttons, light/dark and desktop/mobile dialog, focus and keyboard, scans with loading, empty, error, cancellation and completion, selection across pages, masked credentials, partial import, camera and NVR management, live WHEP, playback and exports. Exercise recording, licensing, and analytics where a test deployment provides them. |
| Authorized lab | Confirm multicast and unicast from Windows and Linux worker placement, container routing, VPN or VLAN paths, blocked multicast, unreachable devices, a supported recorder with internal PoE channels, authenticated ONVIF and RTSP, and actual live/playback after enrollment. |

Record a no-discovery baseline and repeat with the discovery worker at its configured caps while simulating 10,000 registry records and a representative number of active live and playback streams. Run cold and warm caches plus a scan started during heartbeat and reconciliation. Capture scan duration, partial result publication delay, event-loop lag, p50/p95/p99 API latency, CPU, peak RSS, Redis memory and evictions, DB connections and query counts, outbound probe rate, open sockets and cleanup time, MediaMTX error count, and WHEP startup time. Proposed initial acceptance is no discovery-caused stream interruption, fewer than 10% p95 latency increase on representative status, dashboard and playback requests, configured ceilings respected, and no leaked sockets or leases after cancellation. Confirm thresholds with the deployment baseline before rollout.

### Phase 1 results

- All 31 existing backend tests passed under `unittest`, using in-memory SQLite and mocked network dependencies. The suite covers health monitoring, selected dashboard endpoints and MediaMTX reconciliation.
- The frontend production build passed with `npm run build -- --configLoader native` in 70 seconds. The standard Windows config loader failed with `spawn EPERM` and a Tailwind native module load error in this shell. The successful build emitted existing bundle-size warnings and wrote output to a temporary directory.
- OpenAPI inspection confirmed that `CameraRead` and `NVRRead` include `password`, and that the camera and NVR list endpoints declare no application security requirement. Only schema properties were inspected.
- `alembic heads` reported `c9e8d7a6b5f4`. No Alembic upgrade or database mutation ran against the configured database.
- Discovery-specific correctness, MySQL/PostgreSQL parity, real-device behavior, WHEP, playback, recording, and the 10,000-camera workload remain acceptance work. Phase 1 made no application, deployment or database changes.

## 10. Rollback

Disable scheduling and discovery admission first. Cancel queued and running scans and stop the discovery worker after it closes network and storage resources. Expire temporary state without touching registered devices. Revert the UI and discovery API release if required. Keep registered devices and existing MediaMTX paths intact. Handle rollback of any separately approved identity or credential migration in its own tested procedure based on whether enrollment data already depends on it.
