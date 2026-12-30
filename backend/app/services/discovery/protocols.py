import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
from tempfile import TemporaryFile
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from xml.etree import ElementTree as ET

import httpx
from lxml import etree
from zeep.wsse.username import UsernameToken

from app.core.config import DiscoveryScopeConfig
from app.services.discovery.policy import Interface, service_endpoint

SOAP = "http://www.w3.org/2003/05/soap-envelope"
ONVIF_DEVICE = "http://www.onvif.org/ver10/device/wsdl"
DISCOVERY_VERSIONS = (
    ("http://schemas.xmlsoap.org/ws/2005/04/discovery", "http://schemas.xmlsoap.org/ws/2004/08/addressing"),
    ("http://docs.oasis-open.org/ws-dd/ns/discovery/2009/01", "http://www.w3.org/2005/08/addressing"),
)
MULTICAST = ("239.255.255.250", 3702)
MAX_DATAGRAM = 16384
MAX_SOAP = 65536
MAX_COMMAND_OUTPUT = 262144


@dataclass(frozen=True)
class ProbeMatch:
    endpoint: str | None
    endpoint_uuid: str | None
    scopes: tuple[str, ...]


def tag(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def parse_xml(data: bytes, limit: int) -> ET.Element | None:
    if len(data) > limit or b"\x00" in data or b"<!" in data:
        return None
    try:
        return ET.fromstring(data.decode("utf-8"))
    except (ET.ParseError, UnicodeDecodeError):
        return None


def probe_message(discovery: str, addressing: str, message_id: str) -> bytes:
    destination = ("urn:docs-oasis-open-org:ws-dd:ns:discovery:2009:01"
                   if addressing == DISCOVERY_VERSIONS[1][1]
                   else "urn:schemas-xmlsoap-org:ws:2005:04:discovery")
    return (
        f'<s:Envelope xmlns:s="{SOAP}" xmlns:a="{addressing}" xmlns:d="{discovery}">'
        f'<s:Header><a:MessageID>{message_id}</a:MessageID><a:To>{destination}</a:To>'
        f'<a:Action>{discovery}/Probe</a:Action></s:Header><s:Body><d:Probe/></s:Body></s:Envelope>'
    ).encode("ascii")


def parse_probe_matches(
    data: bytes, address: IPv4Address, scope: DiscoveryScopeConfig,
    message_ids: dict[tuple[str, str], str],
) -> list[ProbeMatch]:
    root = parse_xml(data, MAX_DATAGRAM)
    if root is None or root.tag != tag(SOAP, "Envelope"):
        return []
    header, body = root.find(tag(SOAP, "Header")), root.find(tag(SOAP, "Body"))
    if header is None or body is None:
        return []
    for (discovery, addressing), message_id in message_ids.items():
        matches = body.find(tag(discovery, "ProbeMatches"))
        if matches is None or header.findtext(tag(addressing, "RelatesTo"), "").strip() != message_id:
            continue
        if header.findtext(tag(addressing, "Action"), "").strip() != f"{discovery}/ProbeMatches":
            continue
        results = []
        for match in list(matches)[:8]:
            if match.tag != tag(discovery, "ProbeMatch"):
                continue
            endpoints = match.findtext(tag(discovery, "XAddrs"), "").split()[:8]
            # Devices may describe both HTTP and HTTPS addresses. Use HTTPS when present.
            verified = [endpoint for value in endpoints if (endpoint := service_endpoint(value, address, scope))]
            endpoint = next((value for value in verified if value.startswith("https:")), None)
            endpoint = endpoint or next(iter(verified), None)
            reference = match.findtext(f"{tag(addressing, 'EndpointReference')}/{tag(addressing, 'Address')}", "").strip()
            try:
                endpoint_uuid = str(UUID(reference.removeprefix("urn:uuid:"))) if len(reference) <= 45 else None
            except ValueError:
                endpoint_uuid = None
            device_scopes = tuple(value for value in match.findtext(tag(discovery, "Scopes"), "").split()[:16]
                                  if value.startswith("onvif://www.onvif.org/") and len(value) <= 160)
            types = match.findtext(tag(discovery, "Types"), "").split()[:16]
            if device_scopes or any(value.rsplit(":", 1)[-1] == "NetworkVideoTransmitter" for value in types):
                results.append(ProbeMatch(endpoint, endpoint_uuid, device_scopes))
            elif endpoint and urlsplit(endpoint).path == "/onvif/device_service":
                results.append(ProbeMatch(endpoint, endpoint_uuid, ()))
        return results
    return []


async def multicast_matches(interface: Interface, scope: DiscoveryScopeConfig, permits, window: float):
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setblocking(False)
        sock.bind((str(interface.address), 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, interface.address.packed)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        message_ids = {version: f"urn:uuid:{uuid4()}" for version in DISCOVERY_VERSIONS}
        for (discovery, addressing), message_id in message_ids.items():
            await loop.sock_sendto(sock, probe_message(discovery, addressing, message_id), MULTICAST)
        deadline = loop.time() + window
        for _ in range(4096):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                data, peer = await asyncio.wait_for(loop.sock_recvfrom(sock, MAX_DATAGRAM + 1), remaining)
            except (TimeoutError, ConnectionResetError):
                break
            address = IPv4Address(peer[0])
            if permits(address) and address in interface.network:
                for match in parse_probe_matches(data, address, scope, message_ids):
                    yield address, match


def parse_neighbors(text: str, interface: Interface, *, windows: bool) -> dict[IPv4Address, str]:
    neighbors = {}
    for line in text.splitlines():
        words = line.split()
        if windows and len(words) == 3:
            ip, mac, _ = words
        elif not windows and len(words) == 6 and words[5] == interface.name and words[2] == "0x2":
            ip, mac = words[0], words[3]
        else:
            continue
        try:
            address = IPv4Address(ip)
        except ValueError:
            continue
        mac = mac.replace("-", ":").lower()
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac):
            continue
        if mac != "00:00:00:00:00:00" and not int(mac[:2], 16) & 1 and address in interface.network:
            neighbors[address] = mac
    return neighbors


def windows_command_result(args: tuple[str, ...], timeout: float, output: bool) -> bytes | None:
    """Run the local OS helper when Windows' selector loop has no subprocess support."""
    try:
        with (TemporaryFile() if output else nullcontext(subprocess.DEVNULL)) as stdout:
            result = subprocess.run(args, stdout=stdout, stderr=subprocess.DEVNULL, timeout=timeout,
                                    creationflags=subprocess.CREATE_NO_WINDOW, check=False)
            if result.returncode:
                return None
            if not output:
                return b""
            stdout.seek(0)
            data = stdout.read(MAX_COMMAND_OUTPUT + 1)
            return data if len(data) <= MAX_COMMAND_OUTPUT else None
    except (OSError, subprocess.TimeoutExpired):
        return None


async def command_result(args: tuple[str, ...], timeout: float, *, output: bool = False) -> bytes | None:
    try:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE if output else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except NotImplementedError:
        if os.name == "nt":
            return await asyncio.to_thread(windows_command_result, args, timeout, output)
        return None
    except OSError:
        return None
    try:
        async with asyncio.timeout(timeout):
            data = await process.stdout.read(MAX_COMMAND_OUTPUT + 1) if process.stdout else b""
            if len(data) > MAX_COMMAND_OUTPUT:
                return None
            while process.stdout and not process.stdout.at_eof():
                data += await process.stdout.read(MAX_COMMAND_OUTPUT + 1 - len(data))
                if len(data) > MAX_COMMAND_OUTPUT:
                    return None
            return data if await process.wait() == 0 else None
    except TimeoutError:
        return None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def windows_command(name: str) -> str:
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name)


async def neighbors(interface: Interface) -> dict[IPv4Address, str] | None:
    windows = os.name == "nt"
    try:
        if windows:
            output = await command_result((windows_command("arp.exe"), "-a", "-N", str(interface.address)), 2, output=True)
        else:
            with Path("/proc/net/arp").open("rb") as table:
                output = table.read(MAX_COMMAND_OUTPUT + 1)
    except OSError:
        return None
    if output is None or len(output) > MAX_COMMAND_OUTPUT:
        return None
    return parse_neighbors(output.decode(errors="replace"), interface, windows=windows)


def ping_command() -> str | None:
    if os.name == "nt":
        command = windows_command("ping.exe")
        return command if Path(command).is_file() else None
    return shutil.which("ping")


async def ping(command: str, interface: Interface, address: IPv4Address, timeout: float) -> bool:
    if os.name == "nt":
        args = (command, "-4", "-n", "1", "-w", str(int(timeout * 1000)), "-S", str(interface.address), str(address))
        response = await command_result(args, timeout, output=True)
        return bool(response and re.search(rb"\bTTL=\d+", response, re.IGNORECASE))
    args = (command, "-4", "-n", "-c", "1", "-I", str(interface.address), str(address))
    return await command_result(args, timeout) is not None


def onvif_client(interface: Interface, timeout: float, ca_bundle: str | None = None) -> httpx.AsyncClient:
    verify = ssl.create_default_context(cafile=ca_bundle) if ca_bundle else True
    transport = httpx.AsyncHTTPTransport(local_address=str(interface.address), trust_env=False, verify=verify)
    return httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False, timeout=timeout)


async def soap_response(client: httpx.AsyncClient, endpoint: str, namespace: str, operation: str,
                        *, credentials=None, fields=()):
    envelope = etree.Element(tag(SOAP, "Envelope"))
    request = etree.SubElement(etree.SubElement(envelope, tag(SOAP, "Body")), tag(namespace, operation))
    for name, value in fields:
        if isinstance(value, str):
            etree.SubElement(request, tag(namespace, name)).text = value
        else:
            request.append(value)
    if credentials is not None:
        UsernameToken(credentials.username.get_secret_value(), credentials.password.get_secret_value(),
                      use_digest=True).apply(envelope, {})
    headers = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{namespace}/{operation}"',
               "Accept-Encoding": "identity"}
    async with client.stream("POST", endpoint, headers=headers, content=etree.tostring(envelope)) as response:
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            return response.status_code, None
        data = bytearray()
        async for chunk in response.aiter_raw():
            if len(data) + len(chunk) > MAX_SOAP:
                return response.status_code, None
            data.extend(chunk)
        root = parse_xml(data, MAX_SOAP)
        payload = root.find(tag(SOAP, "Body")) if root is not None and root.tag == tag(SOAP, "Envelope") else None
        return response.status_code, payload


async def probe_onvif(client: httpx.AsyncClient, endpoint: str, timeout: float) -> bool:
    try:
        async with asyncio.timeout(timeout):
            status, body = await soap_response(client, endpoint, ONVIF_DEVICE, "GetSystemDateAndTime")
            return status == 200 and body is not None and body.find(tag(ONVIF_DEVICE, "GetSystemDateAndTimeResponse")) is not None
    except (TimeoutError, httpx.HTTPError, OSError):
        return False


async def tcp_service(interface: Interface, address: IPv4Address, port: int, timeout: float, *, rtsp: bool):
    writer = None
    try:
        async with asyncio.timeout(timeout):
            reader, writer = await asyncio.open_connection(str(address), port, family=socket.AF_INET,
                                                          local_addr=(str(interface.address), 0), limit=1024)
            if not rtsp:
                return True, False
            writer.write(b"OPTIONS * RTSP/1.0\r\nCSeq: 1\r\n\r\n")
            await writer.drain()
            line = await reader.readline()
            return True, bool(re.fullmatch(rb"RTSP/1\.[01] [1-5][0-9]{2} [^\r\n]{0,128}\r\n", line))
    except (TimeoutError, OSError, ValueError):
        return writer is not None, False
    finally:
        if writer:
            writer.transport.abort()
