import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import ValidationError

from app.core.config import settings
from app.core.deps import require_admin
from app.models.user import User
from app.schemas.discovery import (
    DeviceType, DiscoveryInterface, DiscoveryInterfaces, DiscoveryPage, DiscoveryStatus, DiscoveryStreams,
    Registration, StartDiscovery, VerifyDevices,
)
from app.services.discovery import policy
from app.services.discovery.jobs import DiscoveryBusy, DiscoveryRateLimit, DiscoveryUnavailable, discovery_jobs

router = APIRouter(prefix="/discovery", tags=["discovery"])


@router.get("/interfaces", response_model=DiscoveryInterfaces)
async def interfaces(user: User = Depends(require_admin)):
    if not discovery_jobs.available:
        return DiscoveryInterfaces(enabled=False, max_hosts=settings.discovery_max_hosts, interfaces=[])
    try:
        local = await asyncio.to_thread(policy.server_interfaces)
    except (OSError, ValueError):
        raise HTTPException(503, "The server could not enumerate its network interfaces.") from None
    scopes = []
    for scope in discovery_jobs.scopes_for(user.id):
        interface = policy.selected_interface(scope, local)
        scopes.append(DiscoveryInterface(
            id=scope.id, name=scope.name, interface=scope.interface, address=str(scope.address),
            detected_range=str(interface.network) if interface else None,
            approved_ranges=[str(network) for network in scope.ranges],
            modes=["onvif", "hybrid", "hybrid_icmp"] if scope.allow_icmp else ["onvif", "hybrid"],
            available=interface is not None,
        ))
    return DiscoveryInterfaces(enabled=True, max_hosts=settings.discovery_max_hosts, interfaces=scopes)


@router.post("/jobs", response_model=DiscoveryStatus, status_code=202)
async def create_job(payload: StartDiscovery, user: User = Depends(require_admin)):
    if not discovery_jobs.available:
        raise HTTPException(503, "Network discovery is disabled or the worker is unavailable.")
    scope = discovery_jobs.scope(payload.scope_id, user.id)
    if scope is None:
        raise HTTPException(404, "Scan scope not found.")
    if payload.mode == "hybrid_icmp" and not scope.allow_icmp:
        raise HTTPException(422, "ICMP is disabled for this network scope.")
    try:
        targets = policy.parse_range(payload.range, scope.ranges, settings.discovery_max_hosts)
        return discovery_jobs.submit(user.id, scope, targets, payload.mode).status()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except DiscoveryUnavailable:
        raise HTTPException(503, "The discovery worker is unavailable.") from None
    except DiscoveryBusy:
        raise HTTPException(409, "A discovery scan is already running on this server.") from None
    except DiscoveryRateLimit:
        delay = str(settings.discovery_start_interval_seconds)
        raise HTTPException(429, "Please wait before starting another scan.", headers={"Retry-After": delay}) from None


@router.get("/jobs", response_model=list[DiscoveryStatus])
async def recent_jobs(user: User = Depends(require_admin)):
    return discovery_jobs.recent(user.id)


async def owned_job(job_id: UUID, user: User = Depends(require_admin)):
    job = discovery_jobs.get(user.id, job_id)
    if job is None or discovery_jobs.scope(job.scope.id, user.id) is None:
        raise HTTPException(404, "Scan job expired or is no longer available. Start a new scan.")
    return job


@router.get("/jobs/{job_id}", response_model=DiscoveryStatus)
async def status(job=Depends(owned_job)):
    return job.status()


@router.get("/jobs/{job_id}/results", response_model=DiscoveryPage)
async def results(
    job=Depends(owned_job),
    offset: int = Query(default=0, ge=0, le=2048),
    limit: int = Query(default=25, ge=1, le=100),
    search: str = Query(default="", max_length=100),
    device_type: DeviceType | None = None,
    registration: Registration | None = None,
):
    needle = search.strip().casefold()
    matches = [device for device in job.results.devices
               if (device_type is None or device.device_type == device_type)
               and (registration is None or device.registration == registration)
               and (not needle or any(needle in value.casefold() for value in
                                      (device.ip, device.mac, device.manufacturer, device.model, device.serial) if value))]
    return DiscoveryPage(total=len(matches), offset=offset, revision=job.results.revision,
                         devices=matches[offset:offset + limit])


@router.post("/jobs/{job_id}/cancel", response_model=DiscoveryStatus)
async def cancel(job=Depends(owned_job)):
    await discovery_jobs.cancel(job)
    return job.status()


async def verification_request(request: Request, user: User, *, single_device=False):
    # Keep plaintext credentials out of automatic request validation error responses.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 32768:
            raise HTTPException(413, "Verification request is too large.")
        body.extend(chunk)
    try:
        payload = VerifyDevices.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Provide a valid job, selected devices and credentials.") from None
    finally:
        body.clear()
    if single_device and len(payload.devices) != 1:
        raise HTTPException(422, "Select one discovered device for stream detection.")
    job = await owned_job(payload.job_id, user)
    devices = {device.id: device for device in job.results.devices}
    requested = []
    seen = set()
    for item in payload.devices:
        device = devices.get(item.id)
        credentials = item.credentials or payload.credentials
        if device is None or not device.endpoint or not credentials or device.endpoint in seen:
            raise HTTPException(422, "Select distinct devices with ONVIF endpoints and provide credentials.")
        seen.add(device.endpoint)
        requested.append((device, credentials))
    return job, requested


def start_verification(job, requested, *, include_streams=False):
    try:
        return discovery_jobs.verify(job, requested, include_streams=include_streams)
    except DiscoveryUnavailable:
        raise HTTPException(503, "The discovery worker is unavailable.") from None
    except DiscoveryBusy:
        raise HTTPException(409, "Wait for the scan or current verification to finish.") from None
    except DiscoveryRateLimit:
        raise HTTPException(429, "Please wait before verifying another group.") from None


@router.post("/devices/verify", response_model=DiscoveryStatus, status_code=202)
async def verify(request: Request, user: User = Depends(require_admin)):
    job, requested = await verification_request(request, user)
    start_verification(job, requested)
    return job.status()


@router.post("/devices/stream-profiles", response_model=DiscoveryStreams)
async def detect_streams(request: Request, user: User = Depends(require_admin)):
    job, requested = await verification_request(request, user, single_device=True)
    profiles = await asyncio.shield(start_verification(job, requested, include_streams=True))
    device, _ = requested[0]
    return DiscoveryStreams(profiles=profiles, message=device.verification_message)
