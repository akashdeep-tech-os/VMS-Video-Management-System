import asyncio
from ipaddress import IPv4Address
import re
from urllib.parse import urlsplit

import httpx
from lxml import etree

from app.schemas.discovery import DiscoveryProfile, DiscoveryStreamProfile
from app.services.discovery import policy, protocols
from app.services.discovery.protocols import ONVIF_DEVICE, SOAP, tag

MEDIA1 = "http://www.onvif.org/ver10/media/wsdl"
MEDIA2 = "http://www.onvif.org/ver20/media/wsdl"
ONVIF_SCHEMA = "http://www.onvif.org/ver10/schema"
STREAM_QUERY = re.compile(r"(?:channel|subtype|stream|streamtype|unicast|multicast)=[0-9]+", re.IGNORECASE)


def safe_label(value: str | None, credentials):
    value = (value or "").strip()
    secret = credentials.password.get_secret_value()
    return value[:120] if value.isprintable() and secret not in value else None


async def operation(client, endpoint, namespace, name, credentials, fields=()):
    code, body = await protocols.soap_response(client, endpoint, namespace, name,
                                               credentials=credentials, fields=fields)
    result = body.find(tag(namespace, name + "Response")) if code == 200 and body is not None else None
    subcode = body.findtext(f"{tag(SOAP, 'Fault')}/{tag(SOAP, 'Code')}/{tag(SOAP, 'Subcode')}/{tag(SOAP, 'Value')}", "") if body is not None else ""
    denied = code in {401, 403} or subcode.rsplit(":", 1)[-1] in {"NotAuthorized", "FailedAuthentication"}
    return result, denied


def safe_stream_port(uri: str, address: IPv4Address, ports: list[int]) -> int | None:
    if len(uri) > 512 or any(ord(character) < 33 or ord(character) > 126 for character in uri):
        return None
    try:
        resource = urlsplit(uri)
        port = resource.port if resource.port is not None else 554
        if resource.scheme == "rtsp" and resource.hostname == str(address) and port in ports and resource.path:
            return port
    except ValueError:
        pass
    return None


def safe_stream_path(uri: str, credentials) -> str | None:
    """Return the approved stream location without the device's URI userinfo."""
    resource = urlsplit(uri)
    if resource.fragment or resource.path.startswith("//") or not re.fullmatch(r"/[a-zA-Z0-9._~/-]*", resource.path):
        return None
    if resource.query and not all(STREAM_QUERY.fullmatch(part) for part in resource.query.split("&")):
        return None
    path = resource.path + (f"?{resource.query}" if resource.query else "")
    if len(path) > 255 or credentials.password.get_secret_value() in path:
        return None
    return path


async def approved_https_endpoints(client, endpoint: str, address: IPv4Address, scope):
    path = urlsplit(endpoint).path
    candidates = [
        candidate for port in dict.fromkeys(scope.https_ports)
        if (candidate := policy.service_endpoint(f"https://{address}:{port}{path}", address, scope))
    ]
    # Confirm ONVIF over the existing certificate-verified client before sending credentials.
    responses = await asyncio.gather(*(protocols.probe_onvif(client, candidate, 2) for candidate in candidates))
    return [candidate for candidate, confirmed in zip(candidates, responses) if confirmed]


async def stream_profiles(client, endpoint, address, scope, credentials, *, include_streams=False):
    services, _ = await operation(client, endpoint, ONVIF_DEVICE, "GetServices", credentials,
                                  (("IncludeCapability", "false"),))
    if services is None:
        return [], []
    advertised = {}
    for service in services.findall(tag(ONVIF_DEVICE, "Service"))[:24]:
        namespace = service.findtext(tag(ONVIF_DEVICE, "Namespace"))
        if namespace in {MEDIA1, MEDIA2}:
            value = service.findtext(tag(ONVIF_DEVICE, "XAddr"), "").strip()
            candidate = policy.service_endpoint(value, address, scope)
            if candidate and urlsplit(candidate).scheme == urlsplit(endpoint).scheme:
                advertised[namespace] = candidate
    fallback_profiles = []
    for namespace in (MEDIA2, MEDIA1):
        if namespace not in advertised:
            continue
        media = advertised[namespace]
        response, _ = await operation(client, media, namespace, "GetProfiles", credentials)
        if response is None:
            continue
        profiles = []
        streams = []
        for profile in response.findall(tag(namespace, "Profiles"))[:8]:
            token = profile.get("token", "")
            if not re.fullmatch(r"[\x21-\x7e]{1,128}", token):
                continue
            name = profile.findtext(tag(ONVIF_SCHEMA, "Name")) or profile.findtext(tag(namespace, "Name"))
            fields = [("ProfileToken", token)]
            if namespace == MEDIA2:
                fields.insert(0, ("Protocol", "RTSP"))
            else:
                setup = etree.Element(tag(namespace, "StreamSetup"))
                etree.SubElement(setup, tag(ONVIF_SCHEMA, "Stream")).text = "RTP-Unicast"
                transport = etree.SubElement(setup, tag(ONVIF_SCHEMA, "Transport"))
                etree.SubElement(transport, tag(ONVIF_SCHEMA, "Protocol")).text = "RTSP"
                fields.insert(0, ("StreamSetup", setup))
            stream, _ = await operation(client, media, namespace, "GetStreamUri", credentials, fields)
            port = None
            label = safe_label(name, credentials) or "Not available"
            if stream is not None:
                uri = stream.findtext(tag(namespace, "Uri")) or stream.findtext(
                    f"{tag(namespace, 'MediaUri')}/{tag(ONVIF_SCHEMA, 'Uri')}", "",
                )
                port = safe_stream_port(uri, address, scope.rtsp_ports)
                if include_streams and port is not None:
                    path = safe_stream_path(uri, credentials)
                    if path is not None:
                        streams.append(DiscoveryStreamProfile(name=label, rtsp_port=port, rtsp_path=path))
            profiles.append(DiscoveryProfile(name=label, rtsp_port=port))
        if profiles and (streams or not include_streams):
            return profiles, streams
        if profiles and not fallback_profiles:
            fallback_profiles = profiles
    return fallback_profiles, []


async def verify_one(client, device, scope, credentials, timeout, *, include_streams=False):
    address = IPv4Address(device.ip)
    endpoint = policy.service_endpoint(device.endpoint or "", address, scope)
    if not endpoint:
        device.verification_message = "The scan did not find an approved ONVIF endpoint for this device."
        return []
    try:
        async with asyncio.timeout(timeout):
            if endpoint.startswith("http:") and not scope.allow_http_verification:
                if not include_streams:
                    device.verification_message = "The device advertised HTTP ONVIF. This scope requires trusted HTTPS."
                    return []

                secure_endpoints = await approved_https_endpoints(client, endpoint, address, scope)
                if not secure_endpoints:
                    ports = ", ".join(map(str, scope.https_ports))
                    device.verification_message = (
                        f"The device advertised HTTP ONVIF. No trusted HTTPS ONVIF service responded on approved port(s) {ports}."
                        if ports else "The device advertised HTTP ONVIF and this scope has no approved HTTPS ports."
                    )
                    return []
                if len(secure_endpoints) > 1:
                    device.verification_message = "Multiple approved HTTPS ONVIF services responded. Select a discovered HTTPS device to identify the stream."
                    return []
                endpoint = secure_endpoints[0]

            device.authentication = "unknown"
            device.profiles = []
            info, denied = await operation(client, endpoint, ONVIF_DEVICE, "GetDeviceInformation", credentials)
            if info is None:
                device.authentication = "failed" if denied else "unknown"
                device.verification_message = ("Authentication failed. Check the device credentials." if denied
                                               else "The device did not return ONVIF device information.")
                return []
            device.authentication = "verified"
            device.verified = True
            device.availability = "reachable"
            for field, name in (("manufacturer", "Manufacturer"), ("model", "Model"), ("serial", "SerialNumber")):
                setattr(device, field, safe_label(info.findtext(tag(ONVIF_DEVICE, name)), credentials))
            device.profiles, streams = await stream_profiles(
                client, endpoint, address, scope, credentials, include_streams=include_streams,
            )
            ports = {profile.rtsp_port for profile in device.profiles if profile.rtsp_port}
            if len(ports) == 1:
                device.rtsp_port = ports.pop()
            device.verification_message = "Device information verified."
            if not device.profiles:
                device.verification_message = "Device information verified. No supported stream profiles were returned."
            return streams
    except (TimeoutError, OSError, httpx.HTTPError):
        device.verification_message = "The device or its media service did not respond over the approved connection."
        return []
