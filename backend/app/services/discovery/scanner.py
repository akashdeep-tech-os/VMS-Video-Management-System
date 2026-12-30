import asyncio
from collections import defaultdict
from contextlib import aclosing
from ipaddress import IPv4Address
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import func, select

from app.core.config import Settings
from app.core.database import SessionLocal
from app.models.camera import Camera
from app.models.nvr import NVR
from app.schemas.discovery import DiscoveryDevice, DiscoverySummary
from app.services.discovery import policy, protocols


class Results:
    def __init__(self, limit: int):
        self.limit = limit
        self.by_address: dict[str, list[DiscoveryDevice]] = defaultdict(list)
        self.devices: list[DiscoveryDevice] = []
        self.rtsp_ports: dict[str, set[int]] = defaultdict(set)
        self.revision = 0

    def observe(self, address: IPv4Address, method: str, *, endpoint=None, endpoint_uuid=None,
                rtsp_port=None, mac=None, reachable=True, verified=False):
        ip = str(address)
        group = self.by_address[ip]
        if endpoint or endpoint_uuid:
            device = next((item for item in group if
                           (endpoint and item.endpoint == endpoint and not
                            (item.endpoint_uuid and endpoint_uuid and item.endpoint_uuid != endpoint_uuid))
                           or (endpoint_uuid and item.endpoint_uuid == endpoint_uuid)), None)
            device = device or next((item for item in group if not (item.endpoint or item.endpoint_uuid)), None)
        else:
            device = next((item for item in group if not (item.endpoint or item.endpoint_uuid)), None)
            if device is None and len(group) == 1:
                device = group[0]
        if device is None:
            if len(self.devices) >= self.limit or len(group) >= 4:
                return
            device = DiscoveryDevice(id=uuid4(), ip=ip, mac=next((row.mac for row in group if row.mac), None))
            group.append(device)
            self.devices.append(device)
        if method not in device.methods:
            device.methods.append(method)
        if endpoint and (not device.endpoint or endpoint.startswith("https:")):
            device.endpoint = endpoint
        device.endpoint_uuid = device.endpoint_uuid or endpoint_uuid
        if rtsp_port:
            self.rtsp_ports[ip].add(rtsp_port)
        if mac:
            for item in group:
                item.mac = mac
        if reachable:
            device.availability = "reachable"
        device.verified = device.verified or verified
        if endpoint or rtsp_port:
            ports = self.rtsp_ports[ip]
            port = next(iter(ports)) if len(ports) == 1 and len(group) == 1 else None
            for item in group:
                item.rtsp_port = port
        self.revision += 1

    def summary(self) -> DiscoverySummary:
        return DiscoverySummary(
            total=len(self.devices),
            cameras=sum(device.device_type == "ip_camera" for device in self.devices),
            recorders=sum(device.device_type in {"nvr", "dvr"} for device in self.devices),
            registered=sum(device.registration == "registered" for device in self.devices),
            new=sum(device.registration == "new" for device in self.devices),
            unverified=sum(not device.verified or device.device_type == "unknown" for device in self.devices),
        )


def registered_endpoints(addresses: list[str]) -> dict[tuple[str, int, int], int]:
    matches: dict[tuple[str, int, int], int] = defaultdict(int)
    with SessionLocal() as db:
        # Batch below SQLite's portable parameter limit. Read identity columns only.
        for offset in range(0, len(addresses), 200):
            batch = addresses[offset:offset + 200]
            cameras = select(Camera.ip_address, Camera.onvif_port, Camera.rtsp_port).where(
                Camera.ip_address.in_(batch), Camera.nvr_id.is_(None),
            )
            nvrs = select(NVR.ip_address, NVR.port, NVR.rtsp_port).where(NVR.ip_address.in_(batch))
            for key in db.execute(cameras.union_all(nvrs)):
                matches[tuple(key)] += 1
    return matches


def registered_identities(serials: set[str]) -> dict[tuple[str, str], int]:
    matches: dict[tuple[str, str], int] = defaultdict(int)
    if not serials:
        return matches
    with SessionLocal() as db:
        cameras = select(Camera.manufacturer, Camera.serial).where(
            Camera.nvr_id.is_(None), func.lower(Camera.serial).in_(serials),
        )
        nvrs = select(NVR.manufacturer, NVR.serial).where(func.lower(NVR.serial).in_(serials))
        for manufacturer, serial in db.execute(cameras.union_all(nvrs)):
            if manufacturer and serial:
                matches[(manufacturer.strip().lower(), serial.strip().lower())] += 1
    return matches


class ProbePacer:
    def __init__(self, rate: int):
        self.interval = 1 / rate
        self.next_at = 0.0

    async def wait(self):
        now = asyncio.get_running_loop().time()
        reserved = max(now, self.next_at)
        self.next_at = reserved + self.interval
        await asyncio.sleep(reserved - now)


async def scan(job, settings: Settings):
    inventory = await asyncio.to_thread(policy.server_interfaces)
    interface = policy.selected_interface(job.scope, inventory)
    if interface is None:
        raise ValueError("The selected server interface is no longer available.")
    excluded = {item.address for item in inventory} | policy.network_endpoints(interface.network)
    for network in job.scope.ranges:
        excluded.update(policy.network_endpoints(network))
    targets = [address for address in job.targets.addresses()
               if policy.safe_target(address, excluded, settings.discovery_denied_ranges)]
    if not targets:
        raise ValueError("This range has no eligible addresses after applying the network policy.")
    target_set = set(targets)
    job.stage = "ONVIF multicast"
    local_targets = policy.parse_range(str(interface.network), [interface.network], interface.network.num_addresses)
    multicast_allowed = (job.targets.first <= local_targets.first and job.targets.last >= local_targets.last
                         and any(interface.network.subnet_of(network) for network in job.scope.ranges)
                         and not any(interface.network.overlaps(network) for network in settings.discovery_denied_ranges))
    if multicast_allowed:
        count = 0
        try:
            matches = protocols.multicast_matches(interface, job.scope, target_set.__contains__, 3)
            async with aclosing(matches):
                async for address, match in matches:
                    job.results.observe(address, "ws_discovery", endpoint=match.endpoint,
                                        endpoint_uuid=match.endpoint_uuid)
                    count += 1
        except OSError:
            job.warnings.append("ONVIF multicast is unavailable on the selected interface.")
        else:
            if not count:
                job.warnings.append("No ONVIF multicast replies. Check ONVIF settings and multicast reachability.")
    else:
        job.warnings.append("ONVIF multicast requires an approved full local subnet. Hybrid can check narrower or routed ranges.")
    if job.mode != "onvif":
        job.stage = "Targeted service discovery"
        job.total = len(targets)
        await hybrid(job, settings, interface, targets)
    job.stage = "Checking device registry"
    await mark_registered(job.results)


async def mark_registered(results: Results, *, identities=()):
    if not results.by_address:
        return
    matches = await asyncio.to_thread(registered_endpoints, list(results.by_address))
    for device in results.devices:
        if not device.endpoint or not device.rtsp_port:
            continue
        count = matches.get((device.ip, urlsplit(device.endpoint).port, device.rtsp_port), 0)
        device.registration = "ambiguous" if count > 1 else "registered" if count else "new"
        results.revision += 1
    identified = [device for device in identities if device.manufacturer and device.serial]
    serials = {device.serial.strip().lower() for device in identified}
    known = await asyncio.to_thread(registered_identities, serials) if serials else {}
    for device in identified:
        count = known.get((device.manufacturer.strip().lower(), device.serial.strip().lower()), 0)
        if count:
            device.registration = "ambiguous" if count > 1 else "registered"
            results.revision += 1


async def hybrid(job, settings: Settings, interface: policy.Interface, targets: list[IPv4Address]):
    timeout = settings.discovery_probe_timeout_seconds
    pacer = ProbePacer(settings.discovery_probes_per_second)
    target_set = set(targets)
    icmp = protocols.ping_command() if job.mode == "hybrid_icmp" else None
    if job.mode == "hybrid_icmp" and not icmp:
        job.warnings.append("ICMP is unavailable on this server. Service probes will continue.")

    async def read_neighbors():
        neighbors = await protocols.neighbors(interface)
        if neighbors is None:
            return False
        for address in neighbors.keys() & target_set:
            job.results.observe(address, "neighbor", mac=neighbors[address], reachable=False)
        return True

    has_neighbors = await read_neighbors()
    # Show protocol results for already observed peers before sweeping the rest of the subnet.
    address_queue = iter(sorted(targets, key=lambda address: str(address) not in job.results.by_address))
    async with protocols.onvif_client(interface, timeout, settings.discovery_ca_bundle) as client:
        async def work():
            for address in address_queue:
                await probe_address(job, interface, address, client, pacer, timeout, icmp)
                job.completed += 1

        async with asyncio.TaskGroup() as group:
            for _ in range(min(settings.discovery_concurrency, len(targets))):
                group.create_task(work())
    if not await read_neighbors() and not has_neighbors:
        job.warnings.append("The interface neighbor table is unavailable. MAC addresses may be missing.")


async def probe_address(job, interface, address, client, pacer: ProbePacer, timeout: float, icmp: str | None):
    for port in dict.fromkeys(job.scope.rtsp_ports):
        await pacer.wait()
        opened, rtsp = await protocols.tcp_service(interface, address, port, timeout, rtsp=True)
        if opened:
            job.results.observe(address, "rtsp" if rtsp else "tcp", rtsp_port=port if rtsp else None)
    for scheme, ports in (("https", job.scope.https_ports), ("http", job.scope.http_ports)):
        for port in dict.fromkeys(ports):
            await pacer.wait()
            opened, _ = await protocols.tcp_service(interface, address, port, timeout, rtsp=False)
            if not opened:
                continue
            job.results.observe(address, "tcp")
            endpoint = f"{scheme}://{address}:{port}/onvif/device_service"
            await pacer.wait()
            if await protocols.probe_onvif(client, endpoint, timeout):
                job.results.observe(address, "onvif", endpoint=endpoint, verified=True)
    if icmp:
        await pacer.wait()
        if await protocols.ping(icmp, interface, address, timeout):
            job.results.observe(address, "icmp")
