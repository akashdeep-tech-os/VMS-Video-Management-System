# Network Discovery pilot

The Device Management discovery dialog runs inventory and ONVIF verification from an approved VMS server network interface. It remains disabled until an administrator provisions a scan scope. Manual Add Device continues through its existing workflow. The [architecture and rollout plan](NETWORK-DISCOVERY-PLAN.md) records the production enrollment gates.

## Data flow

```mermaid
flowchart LR
    Dialog[Device Management dialog] --> API[Admin and scope checks]
    API --> Jobs[Single discovery coordinator]
    Jobs --> Scanner[ONVIF, neighbors, TCP, RTSP and optional ICMP]
    Jobs --> Verify[Guarded ONVIF Media1 and Media2 verification]
    Scanner --> Results[Expiring in-memory results]
    Verify --> Results
    Scanner --> Registry[(Read-only registry lookup)]
    Verify --> Registry
    Results --> API
    API --> Audit[Discovery audit log]
```

## Deployment

Use one FastAPI worker and one backend replica for the pilot. Each discovery job and its results belong to that process. A host-local advisory lock prevents a second process from enabling the local scanner through the same temporary directory. A shared multi-replica coordinator and remote site workers are outside this release. For a Docker deployment, pass the variables explicitly into the backend container. The default bridge exposes the container's own interfaces. Use an approved network attachment with the required routes and multicast visibility for the tester's actual worker. [Docker bridge networking](https://docs.docker.com/engine/network/drivers/bridge/)

Identify the exact interface name and IPv4 source address on the worker. Set the following environment values in an authorized lab deployment, substituting your verified network policy. The example is illustrative.

```dotenv
DISCOVERY_ENABLED=true
DISCOVERY_SCOPES=[{"id":"lab","name":"Camera lab","interface":"Ethernet 2","address":"10.42.6.10","ranges":["10.42.6.0/24"],"admin_ids":[8],"http_ports":[80,8080],"https_ports":[443],"rtsp_ports":[554]}]
DISCOVERY_DENIED_RANGES=["10.42.6.253/32","10.42.6.254/32"]
```

The example excludes two addresses from targeted scans. Multicast requires an approved full local subnet with no overlapping denied range because a probe can reach every multicast listener on the segment. Use Hybrid for a narrowed range, routed subnet, or segment with denied addresses. Neighbor data is available for the attached Layer 2 network. The server accepts single IPv4 addresses, aligned CIDRs, and explicit start–end ranges. Site scopes grant scan access only. They do not assign ownership to rows in the device registry.

| Environment variable | Default and purpose |
|---|---|
| `DISCOVERY_ENABLED` | `false`. Enables bounded discovery for explicitly configured scopes. |
| `DISCOVERY_SCOPES` | `[]`. For each scope supply a unique ID, display name, interface name, source address, and ranges. `admin_ids` restricts the scope to those administrators when supplied. An empty list uses the existing global administrator role. `allow_icmp` and `allow_http_verification` default to `false`. |
| `DISCOVERY_DENIED_RANGES` | `[]`. Add infrastructure addresses and explicitly prohibited ranges. Local server addresses, loopback, link-local and multicast targets are blocked by the worker. |
| `DISCOVERY_MAX_HOSTS` | `256`, with a hard configuration ceiling of `1024`. |
| `DISCOVERY_CONCURRENCY` | `8`, capped at `16`, with one active scan or verification group at a time. |
| `DISCOVERY_PROBES_PER_SECOND` | `24` for targeted probes. The scanner reuses the same budget across addresses. |
| `DISCOVERY_TIMEOUT_SECONDS` | `120` for an entire scan. A full `/24` Hybrid sweep may need a longer job deadline when many addresses time out. The probe rate and concurrency caps still apply. |
| `DISCOVERY_PROBE_TIMEOUT_SECONDS` | `1.5` for individual targeted probes. |
| `DISCOVERY_RESULT_TTL_SECONDS` | `900` after a scan ends, subject to a six-job history cap. A backend restart clears local history. |
| `DISCOVERY_START_INTERVAL_SECONDS` | `15` between scan submissions and between verification groups. |
| `DISCOVERY_CA_BUNDLE` | Optional path to the device trust bundle on the worker. HTTPS requires a trusted certificate valid for the literal device IP. |
| `DISCOVERY_DEVICE_MODELS` | `[]`. Optional JSON rules with `manufacturer`, `model`, and `device_type`. Use documented vendor metadata. The worker applies exact normalized manufacturer and model matches only after authenticated verification. Valid types are `ip_camera`, `nvr`, `dvr`, and `video_encoder`. |
| `DISCOVERY_SCHEDULE` | Unset. Set JSON with `scope_id`, `range`, `actor_id`, `mode`, and `interval_seconds` to enable inventory-only scheduling. The worker checks that the designated administrator is active and authorized. The first run waits one interval, with a minimum five-minute interval. The owner can open its results from Recent scans. |

## API

Routes below use `/api/v1/discovery` and the existing bearer token. A scan accepts `{ "scope_id": "lab", "range": "10.42.6.20-10.42.6.40", "mode": "hybrid" }`.

| Method and route | Behavior |
|---|---|
| `GET /interfaces` | List approved scopes, detected ranges, available interfaces, supported modes, and the address budget. |
| `POST /jobs` | Return `202` and a queued job. Modes are `onvif`, `hybrid`, and `hybrid_icmp`. |
| `GET /jobs` | List the current administrator's recent jobs in permitted scopes. |
| `GET /jobs/{id}` | Return state, work stage, completed and total work, elapsed time, result revision, summary counts, warnings, and verification activity. |
| `GET /jobs/{id}/results` | Return paged rows. Supports `offset`, `limit`, `search`, `device_type`, and `registration`. |
| `POST /jobs/{id}/cancel` | Cancel the job and retain partial results. Calling this after the job ends returns its final state. |
| `POST /devices/verify` | Return `202` and update the named job in the background. Accept `job_id`, a `devices` array of up to 12 `{ id, credentials? }` records, and optional common `credentials` with `username` and `password`. Use result IDs from the job. Common credentials apply only to selected devices without overrides. Poll job status and result revisions for the outcome. |

`401` means sign-in is required. `403` means an administrator role is required. `404` covers an inaccessible or expired scope or job. `409` indicates competing work, `422` indicates invalid range, mode, or device selection, `429` indicates a cooldown, and `503` indicates discovery is disabled or unavailable. Validation errors for verification omit request values.

## Supported evidence and security controls

- WS-Discovery matches response IDs issued by the worker. Results retain an observed ONVIF endpoint reference and normalize addresses, without trusting an advertised address on a different host. Bounded XML parsing rejects DTD declarations and external resources. [ONVIF Core specification](https://www.onvif.org/specs/core/ONVIF-Core-Specification.pdf)
- Hybrid mode reads the Windows or Linux neighbor table and checks previously observed addresses first. It checks configured TCP ports, verifies that RTSP speaks the protocol, and attempts the read-only ONVIF time operation. Use Hybrid when known devices are absent from the multicast results. Optional ICMP requires approval for the scope and a native ping command. TCP, RTSP, MAC, and ICMP observations alone leave the device type unknown.
- Verification uses explicitly submitted credentials with ONVIF UsernameToken, read-only device information and media operations, and verified device-side service addresses. Redirects and proxy inheritance are disabled. The UI shows media profile names and approved RTSP ports. A returned stream URI is treated as metadata, without opening that stream or exposing its path or credentials. HTTP verification requires explicit scope opt-in on a trusted network. [ONVIF Network Interface Specifications](https://www.onvif.org/profiles/specifications/) · [OWASP SSRF Prevention](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html)
- Results are visible only to their administrator owner and only within an authorized scope. Admission, outcomes, and verification counts are logged to `app.audit.discovery`. Discovery stores no device passwords in the registry, Redis, or job results. The existing camera and NVR API credential exposure remains an enrollment blocker.
- Registry matching uses the full observed endpoint tuple and verified manufacturer and serial when available. Conflicting registry matches are marked ambiguous. Current registration records have no site dimension, so a match cannot prove same-site ownership in a deployment with overlapping addresses.

## Acceptance and rollback

Use synthetic cases for automated testing. Run authorized lab tests for real Windows and Linux interfaces, network namespace and VLAN behavior, device authentication, and media interoperability before wider deployment. No database migrations are needed. The 10,000-row SQLite test exercises identity lookup only. It does not qualify MediaMTX, active streams, or a 10,000-camera deployment under concurrent load.

The backend suite passed 41 tests, including 10 discovery tests with mocked network responses and isolated SQLite. Covered cases include authorization, cross-scope isolation, destination checks, cancellation, concurrency, duplicate evidence, ONVIF identity and Media2 verification, and credential redaction. The frontend production build passed with Vite's native config loader. Headless Chromium passed the mocked Device Management flow at desktop and mobile widths, covering the manual Add Device dialog and discovery loading, error, empty, and results states. Focused ESLint passed for the new frontend modules and the header. A broader lint run reported an existing state update in `AddCamera.jsx`'s initial load effect.

To repeat the browser smoke after a frontend build, run `node frontend/tests/discovery-smoke.mjs <build-directory> <chromium-executable>` from the repository root with Node.js 22 or newer. The test serves the built frontend on loopback and mocks its API calls. Live scanning, real-device authentication, MySQL and PostgreSQL interoperability, live streaming, playback, recording, and concurrent fleet-load tests remain deployment acceptance work.

Bulk enrollment and verified NVR channel selection remain gated on protected credential storage, management API hardening, an authoritative site ownership model for overlapping networks, and supported recorder channel enumeration. The pilot performs inventory and verification without changing registered devices or network device settings.

To roll back, remove the schedule configuration, set `DISCOVERY_ENABLED=false`, and restart the backend. Graceful shutdown cancels active work, and restart clears discovery history. Revert the discovery release if the UI entry must also be removed. The database and existing MediaMTX paths need no rollback.

## Implementation files

| Change | Files |
|---|---|
| Added backend | `backend/app/api/routes/discovery.py`, `backend/app/schemas/discovery.py`, and `backend/app/services/discovery/` with `__init__.py`, `jobs.py`, `policy.py`, `protocols.py`, `scanner.py`, and `verification.py` |
| Modified backend | `backend/app/core/config.py`, `backend/app/main.py` |
| Added frontend | `frontend/src/api/discoveryService.js`, `frontend/src/components/cameras/NetworkDiscoveryModal.jsx` |
| Modified frontend | `frontend/src/components/cameras/CameraHeader.jsx`, `frontend/src/pages/settings/AddCamera.jsx` |
| Added tests | `backend/tests/test_discovery.py`, `frontend/tests/discovery-smoke.mjs` |
| Documentation | `NETWORK-DISCOVERY-PLAN.md`, `NETWORK-DISCOVERY.md` |
